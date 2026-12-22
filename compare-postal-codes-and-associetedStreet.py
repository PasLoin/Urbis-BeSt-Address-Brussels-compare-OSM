#!/usr/bin/env python3
"""
Vérifications OSM combinées pour la Région de Bruxelles-Capitale.

=== Partie 1 : relations associatedStreet ===
  - Tags manquants : addr:city, addr:country, addr:postcode
  - Doublons (même name + city + postcode)
  - Adresses (addr:housenumber + addr:street) appartenant à plusieurs
    relations associatedStreet DISTINCTES.
    NB : un objet référencé deux fois dans LA MÊME relation (cas courant
    d'un node portant addr:housenumber="4;6", inscrit une fois par numéro)
    n'est PAS considéré comme une erreur et est donc exclu.
  - Membres manquants : adresses OSM dont addr:street correspond au name
    d'une relation associatedStreet existante, mais qui n'y figurent pas
    comme membre. Si plusieurs relations existent pour la même rue
    (doublons déjà signalés), l'adresse doit être membre d'au moins
    l'une d'elles.
  - Rues sans relation candidate : adresses OSM (addr:street) pour
    lesquelles AUCUNE relation associatedStreet n'existe (à la différence
    des membres manquants ci-dessus, qui supposent qu'une relation existe).
  - Rôles invalides : membres d'une relation associatedStreet dont le
    rôle est absent ou différent de 'street' ou 'house'.
  -> écrit : associated-streets-report.txt
             streets-without-associatedStreet-report.txt



=== Partie 2 : comparaison des codes postaux par adresse ===
  BeSt Address vs OpenStreetMap (calcul spatial point-in-polygon +
  matching spatial avec numéro normalisé).
  - Doublons d'adresses OSM : addr:street + addr:housenumber (normalisés)
    portés par ≥2 objets OSM distincts (node/way), avec distance entre eux.
    Exclut les paires dont le CP (via associatedStreet) diffère. Les
    doublons impliquant un magasin operator="AS Watson Health & Beauty
    Benelux" sont isolés dans un rapport séparé.
  -> écrit : postal_code_report_YYYY-MM-DD.txt
             osm_duplicate_addresses_report_YYYY-MM-DD.txt
             osm_duplicate_addresses_stores_report_YYYY-MM-DD.txt
             postal_codes_geojson/ (debug visuel)



"""

import sys
import os
import glob
import time
import math
import urllib.request
import urllib.error
import zipfile
import unicodedata
import re
import json
from collections import defaultdict
from datetime import datetime, date, timedelta
from itertools import groupby

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except AttributeError:
    pass  # Python < 3.7

from shapely.geometry import Point, Polygon, LineString
from shapely.ops import unary_union
from shapely.prepared import prep
import geopandas as gpd
import osmium
from scipy.spatial import cKDTree
import numpy as np
from pyproj import Transformer


# ===========================================================================
# Constantes partagées
# ===========================================================================

OSM_PBF_FILE = 'brussels_capital_region-latest.osm.pbf'
OSM_PBF_URL = (
    'https://github.com/PasLoin/Osm-python-analyse_Belgium/'
    'releases/download/daily/Brussels-daily.pbf'
)
HEADERS = {'User-Agent': 'Mozilla/5.0 (compatible; UrbIS-Sync/1.0)'}

ASSOC_STREETS_OUTPUT = 'associated-streets-report.txt'
STREETS_WITHOUT_RELATION_OUTPUT = 'streets-without-associatedStreet-report.txt'
ASSOC_STREETS_GEOJSON_OUTPUT = 'associated-streets-report.geojson'
STREETS_WITHOUT_RELATION_GEOJSON_OUTPUT = 'streets-without-associatedStreet-report.geojson'
REQUIRED_TAGS = ('addr:city', 'addr:country', 'addr:postcode')

GPKG_BASE_URL = ('https://urbisdownload.datastore.brussels/BeSt/FullDownload/GPKG/'
                 'BeStBrussels_31370_GPKG_04000_{date}.zip')
GEOJSON_DIR = 'postal_codes_geojson'
BOUNDARY_RELATION_ID = 54094
# .poly (format Osmosis) de la RBC, hébergé dans le repo Osm-python-analyse_Belgium
# (même source que le PBF) plutôt que le service live polygons.openstreetmap.fr —
# plus stable/reproductible pour le CI.
BOUNDARY_POLY_URL = ('https://raw.githubusercontent.com/PasLoin/'
                      'Osm-python-analyse_Belgium/main/pbf_analyse/54094.poly')
REGION_POLY_CACHE = f'region_{BOUNDARY_RELATION_ID}.poly'

_TRANSFORMER = Transformer.from_crs("EPSG:31370", "EPSG:4326", always_xy=True)
_SEARCH_RADIUS_DEG = 0.00045  # ~50m à Bruxelles


# ===========================================================================
# Helpers communs
# ===========================================================================

def normalize(s):
    if not s:
        return ''
    s = s.strip().lower().replace('œ', 'oe')
    s = unicodedata.normalize('NFD', s)
    s = ''.join(c for c in s if unicodedata.category(c) != 'Mn')
    s = ' '.join(s.split())
    return s


def download(url, dest):
    print(f'[DL] Téléchargement de {os.path.basename(url)}...', flush=True)
    print(f'[DL]   URL: {url}', flush=True)
    t0 = time.monotonic()
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=300) as r:
        total = int(r.headers.get('Content-Length', 0))
        print(f'[DL]   HTTP {r.status}, Content-Length={total} bytes', flush=True)
        downloaded = 0
        last_pct_logged = -5
        with open(dest, 'wb') as f:
            while chunk := r.read(65536):
                f.write(chunk)
                downloaded += len(chunk)
                if total > 0:
                    pct = min(downloaded * 100 // total, 100)
                    if pct >= last_pct_logged + 10:
                        print(f'[DL]   {pct:3d}%  ({downloaded/1_000_000:.1f}/{total/1_000_000:.1f} MB)',
                              flush=True)
                        last_pct_logged = pct
    dt = time.monotonic() - t0
    print(f'[DL] Sauvegardé : {dest} ({downloaded/1_000_000:.1f} MB en {dt:.1f}s)', flush=True)


# ===========================================================================
# PARTIE 1 : relations associatedStreet
# ===========================================================================

class AssociatedStreetCollector(osmium.SimpleHandler):
    """Collecte toutes les relations type=associatedStreet, avec leurs membres."""

    def __init__(self):
        super().__init__()
        self.relations = []
        # (type_char, ref) -> liste des relation ids dont l'objet est membre
        # (peut contenir des doublons si l'objet est référencé plusieurs fois
        #  dans LA MÊME relation, ex: addr:housenumber="4;6")
        self.member_to_relations = defaultdict(list)

    def relation(self, r):
        if r.tags.get('type') != 'associatedStreet':
            return
        tags = {t.k: t.v for t in r.tags}
        members = []
        for m in r.members:
            members.append({'type': m.type, 'ref': m.ref, 'role': m.role})
            key = (m.type, m.ref)
            self.member_to_relations[key].append(r.id)

        self.relations.append({'id': r.id, 'tags': tags, 'members': members})


class AddressTagCollector(osmium.SimpleHandler):
    """
    Passe PBF générique : pour un ensemble de (type_char, ref) voulu,
    récupère les tags addr:* de chaque objet correspondant.
    """

    def __init__(self, wanted_keys):
        super().__init__()
        self.wanted = wanted_keys
        self.addr_tags = {}

    def _collect(self, type_char, obj):
        key = (type_char, obj.id)
        if key not in self.wanted:
            return
        tags = {t.k: t.v for t in obj.tags if t.k.startswith('addr:')}
        if tags:
            self.addr_tags[key] = tags

    def node(self, n):
        self._collect('n', n)

    def way(self, w):
        self._collect('w', w)

    def relation(self, r):
        self._collect('r', r)


class AllAddressCollector(osmium.SimpleHandler):
    """
    Collecte TOUS les objets OSM portant à la fois addr:housenumber et
    addr:street (ou addr:street_official), sans filtrage par membership.
    Utilisé pour détecter les adresses absentes de leur relation
    associatedStreet, ainsi que les rues sans relation candidate.

    Capture aussi une position (lat/lon) pour les nodes et ways. Pour les
    relations (multipolygones), la position n'est pas résolue ici : voir
    resolve_relation_positions, qui fait une passe ciblée sur les ways
    membres.
    """

    def __init__(self):
        super().__init__()
        # (type_char, ref) -> dict de tous les tags addr:*
        self.addresses = {}
        # (type_char, ref) -> (lat, lon) | (None, None)
        self.positions = {}
        # rel_id -> [way_id, ...] pour les relations avec addr:* et ≥1 way membre
        self.relation_way_members = {}

    def _collect(self, type_char, obj_id, tags_list, lat, lon):
        tags = {t.k: t.v for t in tags_list}
        hn = tags.get('addr:housenumber')
        street = tags.get('addr:street') or tags.get('addr:street_official')
        if not hn or not street:
            return
        addr_tags = {k: v for k, v in tags.items() if k.startswith('addr:')}
        key = (type_char, obj_id)
        self.addresses[key] = addr_tags
        self.positions[key] = (lat, lon)

    def node(self, n):
        lat = lon = None
        if n.location.valid():
            lat, lon = n.location.lat, n.location.lon
        self._collect('n', n.id, n.tags, lat, lon)

    def way(self, w):
        if not w.tags.get('addr:housenumber'):
            return
        lat = lon = None
        try:
            coords = [(nd.location.lon, nd.location.lat)
                      for nd in w.nodes if nd.location.valid()]
            if len(coords) >= 2:
                geom = None
                if coords[0] == coords[-1] and len(coords) >= 4:
                    try:
                        geom = Polygon(coords)
                        if not geom.is_valid:
                            geom = geom.buffer(0)
                        if geom.is_empty:
                            geom = None
                    except Exception:
                        geom = None
                if geom is None:
                    geom = LineString(coords)
                c = geom.centroid
                if not c.is_empty:
                    lat, lon = c.y, c.x
        except Exception:
            pass
        self._collect('w', w.id, w.tags, lat, lon)

    def relation(self, r):
        way_ids = [m.ref for m in r.members if m.type == 'w']
        if way_ids and r.tags.get('addr:housenumber') and \
           (r.tags.get('addr:street') or r.tags.get('addr:street_official')):
            self.relation_way_members[r.id] = way_ids
        self._collect('r', r.id, r.tags, None, None)


class WayPositionCollector(osmium.SimpleHandler):
    """
    Passe PBF ciblée : calcule le centroïde (lat, lon) de chaque way dont
    l'id figure dans wanted_way_ids. Utilisé pour approximer la position
    des relations multipolygones (bâtiment + cour intérieure, etc.) via
    leurs ways membres.
    """

    def __init__(self, wanted_way_ids):
        super().__init__()
        self.wanted = wanted_way_ids
        self.positions = {}

    def way(self, w):
        if w.id not in self.wanted:
            return
        try:
            coords = [(nd.location.lon, nd.location.lat)
                      for nd in w.nodes if nd.location.valid()]
            if len(coords) < 2:
                return
            geom = None
            if coords[0] == coords[-1] and len(coords) >= 4:
                try:
                    geom = Polygon(coords)
                    if not geom.is_valid:
                        geom = geom.buffer(0)
                    if geom.is_empty:
                        geom = None
                except Exception:
                    geom = None
            if geom is None:
                geom = LineString(coords)
            c = geom.centroid
            if not c.is_empty:
                self.positions[w.id] = (c.y, c.x)
        except Exception:
            pass


class NodePositionCollector(osmium.SimpleHandler):

    def __init__(self, wanted_node_ids):
        super().__init__()
        self.wanted = wanted_node_ids
        self.positions = {}

    def node(self, n):
        if n.id in self.wanted and n.location.valid():
            self.positions[n.id] = (n.location.lat, n.location.lon)


def collect_node_positions(pbf_path, node_ids):
    collector = NodePositionCollector(node_ids)
    collector.apply_file(pbf_path)
    return collector.positions


def resolve_relation_positions(pbf_path, relation_way_members):
    """
    relation_way_members : {rel_id: [way_id, ...]}. Fait une passe PBF
    ciblée sur ces ways (WayPositionCollector), puis moyenne les centroïdes
    des ways membres de chaque relation pour approximer sa position.

    Retourne {rel_id: (lat, lon)} — absent si aucun way membre n'a pu être
    localisé.
    """
    if not relation_way_members:
        return {}

    all_way_ids = {wid for wids in relation_way_members.values() for wid in wids}
    print(f'[OSM] Passe position : {len(all_way_ids)} way(s) membre(s) de '
          f'{len(relation_way_members)} relation(s) à localiser...', flush=True)
    collector = WayPositionCollector(all_way_ids)
    collector.apply_file(pbf_path, locations=True)

    rel_positions = {}
    for rel_id, way_ids in relation_way_members.items():
        pts = [collector.positions[w] for w in way_ids if w in collector.positions]
        if pts:
            rel_positions[rel_id] = (
                sum(p[0] for p in pts) / len(pts),
                sum(p[1] for p in pts) / len(pts),
            )
    return rel_positions


# ---------------------------------------------------------------------------
# Fonctions de vérification
# ---------------------------------------------------------------------------

def check_missing_tags(relations):
    issues = []
    for rel in relations:
        missing = [t for t in REQUIRED_TAGS if t not in rel['tags']]
        if missing:
            issues.append((rel, missing))
    return issues


def _values_conflict(a, b):
    """True seulement si les deux valeurs sont non vides ET différentes."""
    return bool(a) and bool(b) and a != b


def check_duplicates(relations):
    """
    Groupe par name, puis regroupe en clusters les relations qui ne sont
    PAS différenciées par addr:city ou addr:postcode (une valeur vide est
    compatible avec n'importe quelle valeur).
    """
    by_name = defaultdict(list)
    for rel in relations:
        name = rel['tags'].get('name', '').strip()
        if not name:
            continue
        by_name[name].append(rel)

    duplicates = {}
    for name, rels in by_name.items():
        if len(rels) < 2:
            continue
        parent = list(range(len(rels)))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(x, y):
            parent[find(x)] = find(y)

        for i in range(len(rels)):
            ci = rels[i]['tags'].get('addr:city', '').strip()
            pi = rels[i]['tags'].get('addr:postcode', '').strip()
            for j in range(i + 1, len(rels)):
                cj = rels[j]['tags'].get('addr:city', '').strip()
                pj = rels[j]['tags'].get('addr:postcode', '').strip()
                if not _values_conflict(ci, cj) and not _values_conflict(pi, pj):
                    union(i, j)

        clusters = defaultdict(list)
        for i in range(len(rels)):
            clusters[find(i)].append(rels[i])
        for cluster in clusters.values():
            if len(cluster) > 1:
                r0 = cluster[0]
                city = r0['tags'].get('addr:city', '').strip()
                postcode = r0['tags'].get('addr:postcode', '').strip()
                duplicates[(name, city, postcode)] = cluster

    return duplicates


_TYPE_LABELS = {'n': 'node', 'w': 'way', 'r': 'relation'}


def check_multi_membership(handler, pbf_path):
    """
    Trouve les objets adresse (addr:housenumber + addr:street) appartenant à
    ≥2 relations associatedStreet DISTINCTES.

    Un objet peut être référencé plusieurs fois dans la liste de membres
    d'UNE SEULE relation (cas fréquent : un node porte
    addr:housenumber="4;6" et est inscrit une fois par numéro dans la même
    relation). Ce n'est pas une erreur, donc on ne retient l'objet que s'il
    appartient à au moins deux relations *différentes* (set des relation ids).
    """
    multi = {
        key: rel_ids
        for key, rel_ids in handler.member_to_relations.items()
        if len(set(rel_ids)) >= 2
    }
    if not multi:
        return []

    print(f'[OSM] Passe 2 : récupération des tags addr:* pour {len(multi)} objets multi-relations...')
    tag_collector = AddressTagCollector(set(multi.keys()))
    tag_collector.apply_file(pbf_path)

    results = []
    for key, rel_ids in sorted(multi.items()):
        type_char, ref = key
        addr_tags = tag_collector.addr_tags.get(key, {})
        if 'addr:housenumber' not in addr_tags or 'addr:street' not in addr_tags:
            continue
        results.append({
            'type': type_char,
            'ref': ref,
            'addr_tags': addr_tags,
            'relation_ids': sorted(set(rel_ids)),
        })

    return results


def load_all_osm_addresses_with_tags(pbf_path):
    """
    Charge TOUS les objets OSM portant addr:housenumber + addr:street (ou
    addr:street_official), avec tous leurs tags addr:* et leur position.
    Une seule passe PBF pour les nodes/ways, réutilisée par
    check_missing_members ET check_streets_without_relation. Les relations
    (multipolygones) ont leur position résolue via une passe ciblée
    supplémentaire sur leurs ways membres (resolve_relation_positions).

    Retourne (addresses, positions) :
      addresses : {(type_char, ref): {tags addr:*}}
      positions : {(type_char, ref): (lat, lon) | (None, None)}
    """
    print('[OSM] Collecte de toutes les adresses '
          '(addr:housenumber + addr:street)...', flush=True)
    collector = AllAddressCollector()
    collector.apply_file(pbf_path, locations=True)
    print(f'[OSM] {len(collector.addresses)} adresses trouvées', flush=True)

    positions = dict(collector.positions)
    if collector.relation_way_members:
        rel_positions = resolve_relation_positions(
            pbf_path, collector.relation_way_members)
        for rel_id, pos in rel_positions.items():
            positions[('r', rel_id)] = pos
        unresolved = len(collector.relation_way_members) - len(rel_positions)
        if unresolved:
            print(f'[OSM] {unresolved} relation(s) sans position résolue '
                  f'(aucun way membre localisé)', flush=True)

    return collector.addresses, positions


def filter_addresses_to_region(all_addresses, positions, region_prep):
    """
    Retire de all_addresses les objets dont la position est connue ET hors
    du polygone région (buffer du PBF). Les objets sans position connue
    (relations, ways sans géométrie résolue) sont conservés par prudence.
    """
    kept, outside = {}, 0
    for key, addr_tags in all_addresses.items():
        lat, lon = positions.get(key, (None, None))
        if lat is not None and lon is not None:
            if not region_prep.covers(Point(lon, lat)):
                outside += 1
                continue
        kept[key] = addr_tags
    print(f'[REGION] {len(kept)}/{len(all_addresses)} adresses gardées '
          f'({outside} hors Région, buffer du PBF)', flush=True)
    return kept


def check_missing_members(handler, all_addresses):
    """
    Vérifie que toutes les adresses OSM dont addr:street correspond (après
    normalisation) au name d'une relation associatedStreet existante sont
    bien membres de cette relation.

    Si plusieurs relations existent pour la même rue (doublons détectés par
    check_duplicates), l'adresse doit être membre d'au moins l'une d'elles —
    on ne la signale pas si elle appartient à une relation sœur.
    """
    # nom normalisé → ensemble des relation IDs associées
    name_to_rel_ids = defaultdict(set)
    for rel in handler.relations:
        name = rel['tags'].get('name', '').strip()
        if name:
            name_to_rel_ids[normalize(name)].add(rel['id'])

    if not name_to_rel_ids:
        return []

    # rel_id → ensemble des (type_char, ref) membres
    rel_member_set = {
        rel['id']: {(m['type'], m['ref']) for m in rel['members']}
        for rel in handler.relations
    }

    results = []
    for (type_char, ref), addr_tags in sorted(all_addresses.items()):
        street = (addr_tags.get('addr:street') or
                  addr_tags.get('addr:street_official') or '').strip()
        if not street:
            continue

        matching_rels = name_to_rel_ids.get(normalize(street), set())
        if not matching_rels:
            continue  # aucune relation associatedStreet pour cette rue
                      # -> couvert par check_streets_without_relation

        key = (type_char, ref)
        is_member = any(key in rel_member_set.get(rid, set())
                        for rid in matching_rels)
        if not is_member:
            results.append({
                'type':         type_char,
                'ref':          ref,
                'addr_tags':    addr_tags,
                'matching_rels': sorted(matching_rels),
            })

    return results


def check_streets_without_relation(handler, all_addresses):
    """
    Liste les rues (addr:street / addr:street_official, normalisées)
    utilisées par des adresses OSM pour lesquelles AUCUNE relation
    associatedStreet n'existe dans le PBF — donc aucune relation candidate
    à rejoindre. Complémentaire de check_missing_members, qui lui suppose
    qu'une relation existe déjà pour la rue en question.

    NB : se base uniquement sur les noms de relations associatedStreet
    présents dans le PBF (comparaison normalisée, accents/casse ignorés).
    Ne tient pas compte des alias de rue (alt_name, etc. sur les highways) :
    par définition, s'il n'existe aucune relation, il n'y a rien à
    interroger pour retrouver un éventuel alias.

    Retourne une liste de dicts, triée par nombre d'adresses décroissant :
      {'street': nom affiché, 'count': n, 'addresses': [...]}
    """
    known_street_names = {
        normalize(rel['tags'].get('name', '').strip())
        for rel in handler.relations
        if rel['tags'].get('name', '').strip()
    }

    by_street = defaultdict(list)
    for (type_char, ref), addr_tags in all_addresses.items():
        street = (addr_tags.get('addr:street') or
                  addr_tags.get('addr:street_official') or '').strip()
        if not street:
            continue
        norm = normalize(street)
        if norm in known_street_names:
            continue  # une relation associatedStreet existe pour cette rue

        by_street[norm].append({
            'type':      type_char,
            'ref':       ref,
            'addr_tags': addr_tags,
        })

    results = []
    for norm, addrs in by_street.items():
        display_street = (addrs[0]['addr_tags'].get('addr:street') or
                          addrs[0]['addr_tags'].get('addr:street_official') or
                          '').strip()
        results.append({
            'street':    display_street,
            'count':     len(addrs),
            'addresses': sorted(addrs, key=lambda a: (a['type'], a['ref'])),
        })

    results.sort(key=lambda r: (-r['count'], normalize(r['street'])))
    return results


def write_streets_without_relation_report(results, output_path):
    today = date.today().isoformat()
    total_addresses = sum(r['count'] for r in results)

    L = []
    L.append('=' * 72)
    L.append('RAPPORT DES RUES SANS RELATION associatedStreet')
    L.append('Région de Bruxelles-Capitale')
    L.append('=' * 72)
    L.append(f'Date du rapport : {today}')
    L.append('')
    L.append('Rues utilisées par des adresses OSM (addr:street /')
    L.append('addr:street_official) pour lesquelles aucune relation')
    L.append('associatedStreet du même nom (normalisé) n\'existe dans le PBF.')
    L.append('')
    L.append(f'Total : {len(results)} rue(s) sans relation, '
              f'{total_addresses} adresse(s) concernée(s)')
    L.append('')

    for r in results:
        L.append('-' * 72)
        L.append(f'{r["street"]}  ({r["count"]} adresse(s))')
        for a in r['addresses']:
            type_label = _TYPE_LABELS.get(a['type'], a['type'])
            hn = a['addr_tags'].get('addr:housenumber', '')
            ref = f'{type_label}/{a["ref"]}'
            L.append(f'    {ref:<16} n°{hn}  '
                      f'https://www.openstreetmap.org/{type_label}/{a["ref"]}')
        L.append('')

    L.append('=' * 72)
    L.append('FIN DU RAPPORT')
    L.append('=' * 72)

    with open(output_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(L))

    print(f'[OK] Rapport écrit : {output_path}')


def check_wrong_roles(handler, pbf_path):
    """
    Vérifie que chaque membre d'une relation associatedStreet porte un rôle
    valide : 'street' (pour le(s) way(s) de la voirie) ou 'house' (pour les
    adresses). Tout membre sans rôle ou avec un rôle autre est signalé.

    Une passe PBF est effectuée pour enrichir le rapport avec les tags addr:*
    des membres concernés (si disponibles).
    """
    VALID_ROLES = frozenset({'street', 'house'})
    issues = []

    for rel in handler.relations:
        for m in rel['members']:
            if m['role'] not in VALID_ROLES:
                issues.append({
                    'rel_id':   rel['id'],
                    'rel_name': rel['tags'].get('name', '(sans nom)'),
                    'type':     m['type'],
                    'ref':      m['ref'],
                    'role':     m['role'],
                })

    if issues:
        wanted = {(iss['type'], iss['ref']) for iss in issues}
        print(f'[OSM] Passe rôles invalides : récupération des tags pour '
              f'{len(wanted)} membres...', flush=True)
        tc = AddressTagCollector(wanted)
        tc.apply_file(pbf_path)
        for iss in issues:
            iss['addr_tags'] = tc.addr_tags.get((iss['type'], iss['ref']), {})

    return issues


# ---------------------------------------------------------------------------
# Écriture du rapport
# ---------------------------------------------------------------------------

def write_associated_streets_report(relations, missing_issues, duplicates,
                                     multi_membership, rel_tags_map,
                                     missing_members, wrong_roles,
                                     path):
    with open(path, 'w', encoding='utf-8') as f:
        f.write('=== associatedStreet relations – Rapport de vérification ===\n')
        f.write(f'Total relations analysées : {len(relations)}\n\n')

        # --- Tags manquants --------------------------------------------
        f.write(f'--- Tags manquants ({len(missing_issues)} relations) ---\n\n')
        if not missing_issues:
            f.write('Aucun problème détecté.\n\n')
        for rel, missing in missing_issues:
            rid = rel['id']
            name = rel['tags'].get('name', '(sans nom)')
            f.write(
                f'  relation/{rid}  {name}\n'
                f'    manquant : {", ".join(missing)}\n'
                f'    https://www.openstreetmap.org/relation/{rid}\n\n'
            )

        # --- Doublons -----------------------------------------------------
        dup_count = sum(len(v) for v in duplicates.values())
        f.write(f'--- Doublons (même name + city + postcode) '
                f'({dup_count} relations dans {len(duplicates)} groupes) ---\n\n')
        if not duplicates:
            f.write('Aucun doublon détecté.\n\n')
        for (name, city, postcode), rels in sorted(duplicates.items()):
            ctx = f'city={city or "(vide)"}  postcode={postcode or "(vide)"}'
            f.write(f'  « {name} »  ({ctx})\n')
            for rel in rels:
                f.write(
                    f'    relation/{rel["id"]}  '
                    f'https://www.openstreetmap.org/relation/{rel["id"]}\n'
                )
            f.write('\n')

        # --- Multi-membership ----------------------------------------------
        f.write(f'--- Adresses (addr:housenumber + addr:street) dans plusieurs '
                f'associatedStreet distinctes ({len(multi_membership)} objets) ---\n\n')
        if not multi_membership:
            f.write('Aucun problème détecté.\n\n')
        for item in multi_membership:
            type_label = _TYPE_LABELS.get(item['type'], item['type'])
            ref = item['ref']
            addr = item['addr_tags']
            rel_ids = item['relation_ids']

            f.write(f'  {type_label}/{ref}')
            if addr:
                hn = addr.get('addr:housenumber', '')
                st = addr.get('addr:street', '')
                if hn or st:
                    f.write(f'  ({hn} {st})'.rstrip())
            f.write(f'\n    https://www.openstreetmap.org/{type_label}/{ref}\n')

            f.write(f'    membre de {len(rel_ids)} relations :\n')
            for rid in rel_ids:
                rname = rel_tags_map.get(rid, {}).get('name', '(sans nom)')
                f.write(
                    f'      relation/{rid}  {rname}  '
                    f'https://www.openstreetmap.org/relation/{rid}\n'
                )
            f.write('\n')

        # --- Membres manquants -------------------------------------------
        # Triés en premier par nombre de relations candidates (1, puis 2,
        # puis 3+), et à l'intérieur de chaque groupe par addr:street puis
        # addr:housenumber (ordre lexicographique, inchangé).
        f.write(f'--- Adresses absentes de leur relation associatedStreet '
                f'({len(missing_members)} objets) ---\n\n')
        if not missing_members:
            f.write('Aucun problème détecté.\n\n')
        else:
            def _rel_group(item):
                """Clé de groupe : 1, 2, ou 3 (pour 3 et plus)."""
                n = len(item['matching_rels'])
                return n if n <= 2 else 3

            sorted_members = sorted(
                missing_members,
                key=lambda x: (
                    _rel_group(x),
                    x['addr_tags'].get('addr:street', ''),
                    x['addr_tags'].get('addr:housenumber', ''),
                ),
            )

            _group_labels = {
                1: '1 relation candidate',
                2: '2 relations candidates',
                3: '3 relations candidates ou plus',
            }

            for g_key, g_iter in groupby(sorted_members, key=_rel_group):
                group_list = list(g_iter)
                label = _group_labels[g_key]
                f.write(f'  [{label} — {len(group_list)} objet(s)]\n\n')

                for item in group_list:
                    type_label = _TYPE_LABELS.get(item['type'], item['type'])
                    ref = item['ref']
                    tags = item['addr_tags']
                    hn = tags.get('addr:housenumber', '')
                    st = (tags.get('addr:street') or
                          tags.get('addr:street_official') or '')

                    f.write(f'  {type_label}/{ref}')
                    if hn or st:
                        f.write(f'  {hn} {st}'.rstrip())
                    f.write(f'\n    https://www.openstreetmap.org/{type_label}/{ref}\n')
                    f.write(f'    Relation(s) associatedStreet attendue(s) :\n')
                    for rid in item['matching_rels']:
                        rname = rel_tags_map.get(rid, {}).get('name', '(sans nom)')
                        f.write(
                            f'      relation/{rid}  {rname}  '
                            f'https://www.openstreetmap.org/relation/{rid}\n'
                        )
                    f.write('\n')

        # --- Rôles invalides ---------------------------------------------
        n_rels_bad_roles = len({i['rel_id'] for i in wrong_roles}) if wrong_roles else 0
        f.write(f'--- Membres avec rôle manquant ou invalide '
                f'({len(wrong_roles)} membres dans {n_rels_bad_roles} relations) ---\n\n')
        if not wrong_roles:
            f.write('Aucun problème détecté.\n\n')
        for item in sorted(wrong_roles,
                           key=lambda x: (x['rel_name'], x['type'], x['ref'])):
            type_label = _TYPE_LABELS.get(item['type'], item['type'])
            ref = item['ref']
            addr = item.get('addr_tags', {})
            hn = addr.get('addr:housenumber', '')
            st = addr.get('addr:street', '')
            role_display = repr(item['role']) if item['role'] else "'(vide)'"

            f.write(f'  {type_label}/{ref}')
            if hn or st:
                f.write(f'  ({hn} {st})'.rstrip())
            f.write(f'  rôle actuel : {role_display}\n')
            f.write(f'    https://www.openstreetmap.org/{type_label}/{ref}\n')
            f.write(f'    dans relation/{item["rel_id"]}  {item["rel_name"]}  '
                    f'https://www.openstreetmap.org/relation/{item["rel_id"]}\n\n')

    print(f'[OK] Rapport écrit : {path}')


def _point_feature(type_char, ref, positions, check, addr_tags, rel_ids=None,
                   rel_tags_map=None):
    lat, lon = positions.get((type_char, ref), (None, None))
    if lat is None or lon is None:
        return None
    type_label = _TYPE_LABELS.get(type_char, type_char)
    props = {
        'addr:housenumber': addr_tags.get('addr:housenumber', ''),
        'addr:street': (addr_tags.get('addr:street') or
                        addr_tags.get('addr:street_official') or ''),
        'check': check,
        'url': f'https://www.openstreetmap.org/{type_label}/{ref}',
    }
    if rel_ids:
        rel_tags_map = rel_tags_map or {}
        props['relation_count'] = len(rel_ids)
        props['relation_ids'] = ';'.join(str(r) for r in rel_ids)
        props['relation_names'] = ';'.join(
            rel_tags_map.get(r, {}).get('name', '(sans nom)') for r in rel_ids)
        if len(rel_ids) == 1:
            props['source:url'] = f'https://www.openstreetmap.org/relation/{rel_ids[0]}'
        else:
            for n, r in enumerate(rel_ids, 1):
                props[f'source{n}:url'] = f'https://www.openstreetmap.org/relation/{r}'
    return {
        'type': 'Feature',
        'geometry': {'type': 'Point',
                     'coordinates': [round(lon, 7), round(lat, 7)]},
        'properties': props,
    }


def _write_feature_collection(features, path):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'type': 'FeatureCollection', 'features': features},
                  f, ensure_ascii=False, separators=(',', ':'))


def write_associated_streets_geojson(multi_membership, missing_members,
                                      wrong_roles, rel_tags_map, positions,
                                      path=ASSOC_STREETS_GEOJSON_OUTPUT):
    entries = (
        [('missing_member', i, i['matching_rels']) for i in missing_members] +
        [('multi_membership', i, i['relation_ids']) for i in multi_membership] +
        [('wrong_role', i, [i['rel_id']]) for i in wrong_roles]
    )
    features = []
    skipped = 0
    for check, item, rel_ids in entries:
        feat = _point_feature(item['type'], item['ref'], positions, check,
                              item.get('addr_tags', {}), rel_ids, rel_tags_map)
        if feat is None:
            skipped += 1
        else:
            features.append(feat)

    _write_feature_collection(features, path)
    print(f'[OK] GeoJSON écrit : {path} ({len(features)} points, '
          f'{skipped} objet(s) sans position ignoré(s))')


def write_streets_without_relation_geojson(results, positions,
                                           path=STREETS_WITHOUT_RELATION_GEOJSON_OUTPUT):
    features = []
    skipped = 0
    for r in results:
        for a in r['addresses']:
            feat = _point_feature(a['type'], a['ref'], positions,
                                  'street_without_relation', a['addr_tags'])
            if feat is None:
                skipped += 1
            else:
                features.append(feat)

    _write_feature_collection(features, path)
    print(f'[OK] GeoJSON écrit : {path} ({len(features)} points, '
          f'{skipped} objet(s) sans position ignoré(s))')


def build_member_postcode_map(handler, relations):
    """
    Construit {(osm_type, osm_id): postcode} pour chaque objet membre d'au
    moins une relation associatedStreet, à partir du addr:postcode de la
    (ou des) relation(s) dont il est membre.

    osm_type est le mot complet ('node'/'way'/'relation'), pour matcher le
    format utilisé par AddressCollector (Partie 2) — alors que
    handler.member_to_relations utilise le type_char ('n'/'w'/'r').

    Si un objet est membre de plusieurs relations associatedStreet dont les
    addr:postcode diffèrent (cas déjà signalé par check_multi_membership),
    on ne peut rien affirmer de fiable : la valeur retournée est ''
    (inconnu), pour ne jamais invalider un doublon à tort.
    """
    rel_id_to_postcode = {
        rel['id']: rel['tags'].get('addr:postcode', '').strip()
        for rel in relations
    }

    member_postcode = {}
    for (type_char, ref), rel_ids in handler.member_to_relations.items():
        postcodes = {rel_id_to_postcode.get(rid, '') for rid in rel_ids}
        postcodes.discard('')
        pc = next(iter(postcodes)) if len(postcodes) == 1 else ''
        key = (_TYPE_LABELS.get(type_char, type_char), ref)
        member_postcode[key] = pc

    return member_postcode


def run_associated_streets_check(pbf_path, output_path=ASSOC_STREETS_OUTPUT,
                                  streets_without_relation_output=STREETS_WITHOUT_RELATION_OUTPUT):
    print(f'[OSM] Lecture des relations associatedStreet dans {pbf_path}...')
    handler = AssociatedStreetCollector()
    handler.apply_file(pbf_path)
    relations = handler.relations
    print(f'[OSM] {len(relations)} relations associatedStreet trouvées')

    missing_issues = check_missing_tags(relations)
    print(f'[CHECK] {len(missing_issues)} relations avec tags manquants')

    duplicates = check_duplicates(relations)
    print(f'[CHECK] {len(duplicates)} groupes de doublons')

    multi_membership = check_multi_membership(handler, pbf_path)
    print(f'[CHECK] {len(multi_membership)} adresses dans ≥2 associatedStreet distinctes')

    all_addresses, all_positions = load_all_osm_addresses_with_tags(pbf_path)

    print('[REGION] Filtrage des adresses hors Région (buffer du PBF)...',
          flush=True)
    region_poly = fetch_region_polygon()
    region_prep = prep(region_poly)
    all_addresses = filter_addresses_to_region(
        all_addresses, all_positions, region_prep)

    missing_members = check_missing_members(handler, all_addresses)
    print(f'[CHECK] {len(missing_members)} adresses absentes de leur associatedStreet')

    streets_without_relation = check_streets_without_relation(handler, all_addresses)
    streets_without_relation_addr_count = sum(
        r['count'] for r in streets_without_relation)
    print(f'[CHECK] {len(streets_without_relation)} rues sans relation '
          f'associatedStreet candidate '
          f'({streets_without_relation_addr_count} adresses concernées)')

    wrong_roles = check_wrong_roles(handler, pbf_path)
    print(f'[CHECK] {len(wrong_roles)} membres avec rôle manquant ou invalide')

    rel_tags_map = {rel['id']: rel['tags'] for rel in relations}

    write_associated_streets_report(
        relations, missing_issues, duplicates,
        multi_membership, rel_tags_map,
        missing_members, wrong_roles,
        output_path,
    )

    write_streets_without_relation_report(
        streets_without_relation, streets_without_relation_output)

    unlocated = {(i['type'], i['ref']) for i in wrong_roles
                 if (i['type'], i['ref']) not in all_positions}
    unlocated_nodes = {ref for t, ref in unlocated if t == 'n'}
    unlocated_ways = {ref for t, ref in unlocated if t == 'w'}
    if unlocated_nodes:
        for ref, pos in collect_node_positions(pbf_path, unlocated_nodes).items():
            all_positions[('n', ref)] = pos
    if unlocated_ways:
        way_collector = WayPositionCollector(unlocated_ways)
        way_collector.apply_file(pbf_path, locations=True)
        for ref, pos in way_collector.positions.items():
            all_positions[('w', ref)] = pos

    write_associated_streets_geojson(
        multi_membership, missing_members, wrong_roles,
        rel_tags_map, all_positions)

    write_streets_without_relation_geojson(
        streets_without_relation, all_positions)

    return build_member_postcode_map(handler, relations), region_poly


# ===========================================================================
# PARTIE 2 : comparaison des codes postaux par adresse
# ===========================================================================

def find_latest_best_gpkg_url(max_days=60,
                              per_request_timeout=10,
                              total_timeout=180,
                              max_consecutive_timeouts=5):
    """
    Cherche le GPKG 04000 le plus récent en testant les dates des `max_days`
    derniers jours via une requête HEAD.
    """
    print(f'[BeSt] Recherche du GPKG 04000 le plus récent', flush=True)
    print(f'[BeSt]   max_days={max_days}, '
          f'per_request_timeout={per_request_timeout}s, '
          f'total_timeout={total_timeout}s', flush=True)
    print(f'[BeSt]   URL pattern: {GPKG_BASE_URL}', flush=True)

    today = date.today()
    start = time.monotonic()
    consecutive_timeouts = 0

    for delta in range(max_days):
        elapsed = time.monotonic() - start
        if elapsed > total_timeout:
            print(f'[BeSt] ⏱  Timeout global atteint ({elapsed:.0f}s > {total_timeout}s) — abandon.',
                  flush=True)
            break

        d = today - timedelta(days=delta)
        date_str = d.strftime('%Y%m%d')
        url = GPKG_BASE_URL.format(date=date_str)
        prefix = f'[BeSt] [{delta+1:02d}/{max_days}] {date_str}'

        t0 = time.monotonic()
        try:
            req = urllib.request.Request(url, method='HEAD', headers=HEADERS)
            with urllib.request.urlopen(req, timeout=per_request_timeout) as r:
                dt = time.monotonic() - t0
                status = r.status
                if status == 200:
                    size = r.headers.get('Content-Length', '?')
                    print(f'{prefix} → HTTP 200 ✓ ({dt:.1f}s, Content-Length={size}) — TROUVÉ',
                          flush=True)
                    print(f'[BeSt] URL : {url}', flush=True)
                    return d, url
                else:
                    print(f'{prefix} → HTTP {status} ({dt:.1f}s)', flush=True)
                    consecutive_timeouts = 0

        except urllib.error.HTTPError as e:
            dt = time.monotonic() - t0
            print(f'{prefix} → HTTP {e.code} {e.reason} ({dt:.1f}s)', flush=True)
            consecutive_timeouts = 0

        except urllib.error.URLError as e:
            dt = time.monotonic() - t0
            reason = e.reason
            is_timeout = isinstance(reason, TimeoutError) or 'timed out' in str(reason).lower()
            print(f'{prefix} → URLError: {reason} ({dt:.1f}s)', flush=True)
            if is_timeout:
                consecutive_timeouts += 1
            else:
                consecutive_timeouts = 0

        except TimeoutError as e:
            dt = time.monotonic() - t0
            print(f'{prefix} → TimeoutError ({dt:.1f}s)', flush=True)
            consecutive_timeouts += 1

        except Exception as e:
            dt = time.monotonic() - t0
            print(f'{prefix} → {type(e).__name__}: {e} ({dt:.1f}s)', flush=True)
            consecutive_timeouts = 0

        if consecutive_timeouts >= max_consecutive_timeouts:
            print(f'[BeSt] ⚠  {consecutive_timeouts} timeouts consécutifs — '
                  f'le serveur urbisdownload.datastore.brussels semble indisponible. Abandon.',
                  flush=True)
            break

    print(f'[ERREUR] Aucun GPKG 04000 trouvé après {delta+1} tentatives '
          f'({time.monotonic()-start:.0f}s écoulés).', flush=True)
    sys.exit(1)


def extract_gpkg(zip_path):
    print(f'[ZIP] Extraction de {zip_path}...')
    with zipfile.ZipFile(zip_path, 'r') as z:
        gpkg_files = [f for f in z.namelist() if f.endswith('.gpkg')]
        if not gpkg_files:
            print('[ERREUR] Aucun .gpkg dans le ZIP.')
            sys.exit(1)
        gpkg_name = gpkg_files[0]
        out_path = os.path.abspath(gpkg_name)
        if not out_path.startswith(os.path.abspath('.') + os.sep):
            print('[ERREUR] Nom .gpkg invalide.')
            sys.exit(1)
        z.extract(gpkg_name, '.')
        print(f'[ZIP] Extrait : {gpkg_name}')
        return gpkg_name


def load_best_spatial_index(gpkg_path):
    """
    Retourne (kdtree, lons, lats, norm_nbrs, postcodes, whitelist) sur les
    adresses BeSt current. KDTree indexé sur (lon, lat) WGS84.
    """
    print(f'[BeSt] Lecture spatiale de {gpkg_path}...')
    addr_gdf = gpd.read_file(gpkg_path, layer='BrusselsAddressL72_04000')
    if 'status' in addr_gdf.columns:
        addr_gdf = addr_gdf[addr_gdf['status'].str.lower().str.contains('current', na=False)]

    lons, lats, norm_nbrs, postcodes = [], [], [], []
    skipped = 0
    for _, row in addr_gdf.iterrows():
        nbr = str(row.get('housenumber') or '').strip()
        if not nbr:
            skipped += 1
            continue
        pc = str(row.get('haspostalinfo_objectidentifier') or '').strip()
        if not (pc.isdigit() and len(pc) == 4):
            skipped += 1
            continue
        x = row.get('x')
        y = row.get('y')
        if x is None or y is None or (x == 0 and y == 0):
            skipped += 1
            continue
        try:
            lon, lat = _TRANSFORMER.transform(float(x), float(y))
        except Exception:
            skipped += 1
            continue
        lons.append(lon)
        lats.append(lat)
        norm_nbrs.append(normalize(nbr))
        postcodes.append(pc)

    lons = np.array(lons)
    lats = np.array(lats)
    coords = np.column_stack([lons, lats])
    tree = cKDTree(coords)
    print(f'[BeSt] {len(lons)} adresses indexées ({skipped} ignorées)')

    brussels_postal_codes = frozenset(postcodes)
    print(f'[BeSt] {len(brussels_postal_codes)} codes postaux distincts dans BeSt : '
          f'{sorted(brussels_postal_codes)}', flush=True)
    return tree, lons, lats, norm_nbrs, postcodes, brussels_postal_codes


def lookup_best_zipcode(lon, lat, norm_nbr, tree, lons, lats, norm_nbrs, postcodes):
    """
    Cherche dans le KDTree BeSt le point le plus proche du point OSM (lon, lat)
    ayant le même numéro normalisé, dans un rayon de 50m.
    """
    idxs = tree.query_ball_point([lon, lat], r=_SEARCH_RADIUS_DEG)
    if not idxs:
        return None
    matches = [i for i in idxs if norm_nbrs[i] == norm_nbr]
    if not matches:
        return None
    best = min(matches, key=lambda i: (lons[i]-lon)**2 + (lats[i]-lat)**2)
    return postcodes[best]


class PostalCodeHandler(osmium.SimpleHandler):
    """Collecte les relations boundary=postal_code (way members + tags) et
    les coordonnées de tous les ways nécessaires."""

    def __init__(self):
        super().__init__()
        self.relations    = {}   # pc -> [(way_id, role), ...]
        self.relation_ids = {}   # pc -> osm relation id
        self.ways         = {}   # way_id -> [(lon, lat), ...]

    def way(self, w):
        coords = []
        for n in w.nodes:
            if n.location.valid():
                coords.append((n.location.lon, n.location.lat))
        if coords:
            self.ways[w.id] = coords

    def relation(self, r):
        tags = r.tags
        if tags.get('type') != 'boundary' or tags.get('boundary') != 'postal_code':
            return
        pc = (tags.get('postal_code') or tags.get('ref') or '').strip()
        if pc.isdigit() and len(pc) == 4:
            self.relations[pc]    = [(m.ref, m.role) for m in r.members if m.type == 'w']
            self.relation_ids[pc] = r.id


def _close_enough(p1, p2, tol=1e-7):
    return abs(p1[0]-p2[0]) < tol and abs(p1[1]-p2[1]) < tol


def _chain_ways(segments):
    """Assemble une liste de segments en anneaux fermés."""
    segs = [list(s) for s in segments if len(s) >= 2]
    rings = []

    while segs:
        ring = list(segs.pop(0))
        changed = True
        while changed:
            changed = False
            for i, seg in enumerate(segs):
                if not seg:
                    continue
                if _close_enough(ring[-1], seg[0]):
                    ring.extend(seg[1:])
                    segs.pop(i)
                    changed = True
                    break
                elif _close_enough(ring[-1], seg[-1]):
                    ring.extend(reversed(seg[:-1]))
                    segs.pop(i)
                    changed = True
                    break
                elif _close_enough(ring[0], seg[-1]):
                    ring = seg[:-1] + ring
                    segs.pop(i)
                    changed = True
                    break
                elif _close_enough(ring[0], seg[0]):
                    ring = list(reversed(seg[1:])) + ring
                    segs.pop(i)
                    changed = True
                    break
        if len(ring) >= 3 and not _close_enough(ring[0], ring[-1]):
            ring.append(ring[0])
        if len(ring) >= 4:
            rings.append(ring)

    return rings


def _safe_polygon(coords):
    """Construit un Polygon valide depuis une liste de coords, en réparant si besoin."""
    try:
        p = Polygon(coords)
    except Exception:
        return None
    if not p.is_valid:
        p = p.buffer(0)
    if p.is_empty:
        return None
    return p


def _parse_poly_file(text):
    """Parse le format Osmosis .poly. Retourne [(is_hole, [(lon,lat),...]), ...]."""
    rings = []
    state = 'header'
    is_hole = False
    current = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if state == 'header':
            state = 'between_sections'
            continue
        if state == 'between_sections':
            if line == 'END':
                break
            is_hole = line.startswith('!')
            current = []
            state = 'in_section'
            continue
        if state == 'in_section':
            if line == 'END':
                if len(current) >= 3:
                    rings.append((is_hole, current))
                state = 'between_sections'
                continue
            parts = line.split()
            if len(parts) >= 2:
                try:
                    current.append((float(parts[0]), float(parts[1])))
                except ValueError:
                    pass
    return rings


def _build_region_polygon(rings):
    """Construit un (Multi)Polygon Shapely depuis les rings .poly."""
    if not rings:
        return None

    outers, holes = [], []
    for is_hole, ring in rings:
        if len(ring) < 3:
            continue
        if ring[0] != ring[-1]:
            ring = list(ring) + [ring[0]]
        (holes if is_hole else outers).append(ring)

    polys = []
    for outer in outers:
        outer_poly = _safe_polygon(outer)
        if outer_poly is None or outer_poly.geom_type != 'Polygon':
            continue
        applicable_holes = []
        for hole in holes:
            hp = _safe_polygon(hole)
            if hp is not None and outer_poly.contains(hp):
                applicable_holes.append(hole)
        if applicable_holes:
            try:
                p = Polygon(outer, applicable_holes)
                if not p.is_valid:
                    p = p.buffer(0)
                polys.append(p if not p.is_empty else outer_poly)
            except Exception:
                polys.append(outer_poly)
        else:
            polys.append(outer_poly)

    if not polys:
        return None
    return polys[0] if len(polys) == 1 else unary_union(polys)


def fetch_region_polygon():
    """Récupère le polygone de la RBC (.poly Osmosis, avec cache local)."""
    if os.path.isfile(REGION_POLY_CACHE):
        print(f'[REGION] Cache trouvé : {REGION_POLY_CACHE}', flush=True)
        with open(REGION_POLY_CACHE, 'r', encoding='utf-8') as f:
            text = f.read()
    else:
        print(f'[REGION] Téléchargement : {BOUNDARY_POLY_URL}', flush=True)
        last_err = None
        text = None
        for attempt in range(3):
            t0 = time.monotonic()
            try:
                req = urllib.request.Request(BOUNDARY_POLY_URL, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=60) as r:
                    text = r.read().decode('utf-8', errors='replace')
                dt = time.monotonic() - t0
                print(f'[REGION] Tentative {attempt+1} → HTTP {r.status} '
                      f'({len(text)} bytes en {dt:.1f}s)', flush=True)
                if 'END' in text and len(text) > 100:
                    break
                print(f'[REGION] Réponse suspecte (pas un .poly valide), retry...',
                      flush=True)
                text = None
            except Exception as e:
                last_err = e
                print(f'[REGION] Tentative {attempt+1} échouée : '
                      f'{type(e).__name__}: {e}', flush=True)
                time.sleep(2)
        if text is None:
            print(f'[ERREUR] Impossible de récupérer le polygone Région ({last_err})',
                  flush=True)
            sys.exit(1)
        with open(REGION_POLY_CACHE, 'w', encoding='utf-8') as f:
            f.write(text)
        print(f'[REGION] Sauvegardé dans le cache : {REGION_POLY_CACHE}', flush=True)

    rings = _parse_poly_file(text)
    print(f'[REGION] {len(rings)} ring(s) parsé(s) '
          f'({sum(1 for h,_ in rings if not h)} outer, '
          f'{sum(1 for h,_ in rings if h)} hole)', flush=True)
    poly = _build_region_polygon(rings)
    if poly is None or poly.is_empty:
        print('[ERREUR] Polygone Région invalide ou vide.', flush=True)
        sys.exit(1)
    print(f'[REGION] Polygone construit : type={poly.geom_type}, '
          f'area={poly.area:.6f} deg² (~{poly.area * 12321:.1f} km² approx)',
          flush=True)
    return poly


def filter_postal_polygons_to_region(postal_polygons, region_poly, whitelist):
    """
    1. Rejette tout polygone dont le CP n'est pas dans `whitelist` (BeSt).
    2. Clip les polygones gardés à la Région.
    """
    filtered = {}
    rejected_whitelist = []
    rejected_clip      = []

    for pc, geom in postal_polygons.items():
        if pc not in whitelist:
            rejected_whitelist.append(pc)
            continue
        try:
            clipped = geom.intersection(region_poly)
            if not clipped.is_valid:
                clipped = clipped.buffer(0)
        except Exception as e:
            print(f'[REGION] CP {pc}: intersection échouée ({e}), gardé brut',
                  flush=True)
            filtered[pc] = geom
            continue
        if clipped.is_empty:
            rejected_clip.append(pc)
            continue
        filtered[pc] = clipped

    if rejected_whitelist:
        print(f'[REGION] {len(rejected_whitelist)} CP hors whitelist BeSt rejetés : '
              f'{sorted(rejected_whitelist)}', flush=True)
    if rejected_clip:
        print(f'[REGION] {len(rejected_clip)} CP rejetés (clip vide) : '
              f'{sorted(rejected_clip)}', flush=True)
    print(f'[REGION] {len(filtered)} polygones CP gardés sur '
          f'{len(postal_polygons)}', flush=True)
    return filtered


def build_postal_polygons(pbf_path):
    """Construit les polygones boundary=postal_code à partir du PBF."""
    print('[PC] Collecte des relations boundary=postal_code...')
    handler = PostalCodeHandler()
    handler.apply_file(pbf_path, locations=True)
    print(f'[PC] {len(handler.relations)} relations trouvées')
    if not handler.relations:
        return {}, {}

    postal_polygons = {}
    for pc, way_refs in handler.relations.items():
        outer_segs = []
        inner_segs = []
        for wid, role in way_refs:
            coords = handler.ways.get(wid, [])
            if len(coords) < 2:
                continue
            if role == 'inner':
                inner_segs.append(coords)
            else:
                outer_segs.append(coords)

        if not outer_segs:
            print(f'[WARN] CP {pc} : aucun way outer dans la relation')
            continue

        try:
            outer_rings = _chain_ways(outer_segs)
            inner_rings = _chain_ways(inner_segs)

            if not outer_rings:
                print(f'[WARN] CP {pc} : impossible d\'assembler les rings outer')
                continue

            inner_polys = []
            for iring in inner_rings:
                ip = _safe_polygon(iring)
                if ip is not None and ip.geom_type == 'Polygon':
                    inner_polys.append(ip)

            polys = []
            for oring in outer_rings:
                outer_poly = _safe_polygon(oring)
                if outer_poly is None:
                    continue

                holes_coords = []
                for ip in inner_polys:
                    if outer_poly.contains(ip):
                        try:
                            holes_coords.append(list(ip.exterior.coords))
                        except AttributeError:
                            pass

                if holes_coords:
                    try:
                        p = Polygon(outer_poly.exterior.coords, holes_coords)
                        if not p.is_valid:
                            p = p.buffer(0)
                        if p.is_empty:
                            p = outer_poly
                    except Exception:
                        p = outer_poly
                else:
                    p = outer_poly

                if not p.is_empty:
                    polys.append(p)

            if polys:
                geom = unary_union(polys) if len(polys) > 1 else polys[0]
                if not geom.is_valid:
                    geom = geom.buffer(0)
                postal_polygons[pc] = geom
        except Exception as e:
            print(f'[WARN] Polygone {pc} ignoré : {e}')

    print(f'[PC] {len(postal_polygons)} polygones construits')
    return postal_polygons, handler.relation_ids


def export_postal_polygons_geojson(postal_polygons, relation_ids,
                                   region_poly=None, output_dir=GEOJSON_DIR):
    """Debug : exporte chaque polygone postal_code OSM en GeoJSON (+ combiné + région)."""
    if not postal_polygons:
        print('[GEOJSON] Aucun polygone à exporter.')
        return

    os.makedirs(output_dir, exist_ok=True)

    records = []
    for pc in sorted(postal_polygons.keys()):
        geom = postal_polygons[pc]
        rel_id = relation_ids.get(pc)
        props = {
            'postal_code':    pc,
            'osm_relation_id': rel_id,
            'osm_url':        f'https://www.openstreetmap.org/relation/{rel_id}' if rel_id else None,
            'geometry_type': geom.geom_type,
            'area_deg2':     round(geom.area, 8),
        }
        try:
            gdf = gpd.GeoDataFrame([props], geometry=[geom], crs='EPSG:4326')
            out_path = os.path.join(output_dir, f'postal_code_{pc}.geojson')
            gdf.to_file(out_path, driver='GeoJSON')
        except Exception as e:
            print(f'[WARN] Export GeoJSON {pc} échoué : {e}')
            continue
        records.append((props, geom))

    if records:
        try:
            gdf = gpd.GeoDataFrame(
                [r[0] for r in records],
                geometry=[r[1] for r in records],
                crs='EPSG:4326',
            )
            combined_path = os.path.join(output_dir, '_all_postal_codes.geojson')
            gdf.to_file(combined_path, driver='GeoJSON')
        except Exception as e:
            print(f'[WARN] Export GeoJSON combiné échoué : {e}')

    if region_poly is not None:
        try:
            gdf = gpd.GeoDataFrame(
                [{'name': 'Région de Bruxelles-Capitale',
                  'osm_relation_id': BOUNDARY_RELATION_ID,
                  'source': BOUNDARY_POLY_URL}],
                geometry=[region_poly],
                crs='EPSG:4326',
            )
            gdf.to_file(os.path.join(output_dir, '_region_brussels.geojson'),
                        driver='GeoJSON')
        except Exception as e:
            print(f'[WARN] Export GeoJSON région échoué : {e}', flush=True)

    print(f'[GEOJSON] {len(records)} polygones exportés dans {output_dir}/')


def find_postal_code(lon, lat, postal_polygons, prepared_cache):
    pt = Point(lon, lat)
    for pc, geom in postal_polygons.items():
        if pc not in prepared_cache:
            prepared_cache[pc] = prep(geom)
        if prepared_cache[pc].covers(pt):
            return pc
    best_pc   = None
    best_dist = float('inf')
    for pc, geom in postal_polygons.items():
        d = geom.distance(pt)
        if d < best_dist:
            best_dist = d
            best_pc   = pc
    if best_pc is not None and best_dist < 0.0001:
        return best_pc
    return None


class AddressCollector(osmium.SimpleHandler):
    """
    Collecte les adresses OSM (addr:housenumber + addr:street[_official]).

    NB : le tag addr:postcode n'est plus utilisé ni reporté (le code postal
    est toujours recalculé spatialement via boundary=postal_code).
    """

    def __init__(self):
        super().__init__()
        self.addresses   = []
        self.multi_count = 0  # nb d'adresses issues d'un éclatement "24;30"

    def _process(self, osm_type, osm_id, tags, lat, lon):
        housenumber_raw = tags.get('addr:housenumber')
        street = tags.get('addr:street') or tags.get('addr:street_official')
        if not housenumber_raw or not street or lat is None or lon is None:
            return

        # Convention OSM : addr:housenumber="24;30" représente UNE porte qui
        # regroupe DEUX adresses postales (24 et 30). On émet une entrée par
        # numéro distinct.
        housenumbers = [h.strip() for h in str(housenumber_raw).split(';') if h.strip()]
        if not housenumbers:
            return
        is_multi = len(housenumbers) > 1

        for hn in housenumbers:
            entry = {
                'osm_type':        osm_type,
                'osm_id':          osm_id,
                'street':          street,
                'housenumber':     hn,
                'housenumber_raw': housenumber_raw if is_multi else None,
                'operator':        tags.get('operator'),
                'lat':             lat,
                'lon':             lon,
            }
            self.addresses.append(entry)
            if is_multi:
                self.multi_count += 1

    def node(self, n):
        if n.location.valid():
            self._process('node', n.id, n.tags, n.location.lat, n.location.lon)

    def way(self, w):
        if not w.tags.get('addr:housenumber'):
            return
        try:
            coords = []
            for nd in w.nodes:
                if nd.location.valid():
                    coords.append((nd.location.lon, nd.location.lat))
            if len(coords) < 2:
                return

            geom = None
            if coords[0] == coords[-1] and len(coords) >= 4:
                try:
                    geom = Polygon(coords)
                    if not geom.is_valid:
                        geom = geom.buffer(0)
                    if geom.is_empty:
                        geom = None
                except Exception:
                    geom = None
            if geom is None:
                geom = LineString(coords)

            c = geom.centroid
            if c.is_empty:
                return
            self._process('way', w.id, w.tags, c.y, c.x)
        except Exception:
            pass


def load_osm_addresses(pbf_path):
    print('[OSM] Collecte des adresses...', flush=True)
    h = AddressCollector()
    h.apply_file(pbf_path, locations=True)
    print(f'[OSM] {len(h.addresses)} adresses, '
          f'{h.multi_count} issues d\'un addr:housenumber multi (ex: "24;30")',
          flush=True)
    return h.addresses


# ---------------------------------------------------------------------------
# Doublons d'adresses OSM (même rue + numéro portés par ≥2 objets distincts)
# ---------------------------------------------------------------------------

def _haversine_m(lat1, lon1, lat2, lon2):
    """Distance approximative en mètres entre deux points lat/lon (WGS84)."""
    R = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (math.sin(dphi / 2) ** 2 +
         math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(a))


WATSON_OPERATOR = 'AS Watson Health & Beauty Benelux'


def check_duplicate_osm_addresses(osm_addresses, member_postcode=None):
    """
    Détecte les adresses OSM en doublon : même (addr:street,
    addr:housenumber), normalisés, portés par ≥2 objets OSM DISTINCTS
    (node/way différents). Deux objets distincts avec la même adresse sont
    un doublon à corriger (fusion la plupart du temps) ; la distance
    calculée dans le rapport ne sert qu'à indiquer si c'est un doublon
    "proche" (objet non fusionné après import bâtiment, fusion rapide) ou
    "éloigné" (à examiner avant fusion : un des deux objets est peut-être
    mal placé).

    Filtre code postal (via associatedStreet) :
    si les objets candidats sont chacun membres d'une relation
    associatedStreet, et que ces relations ont des addr:postcode connus et
    DIFFÉRENTS, alors ce ne sont pas des doublons — juste deux rues
    homonymes dans des communes/CP différents (cas fréquent à Bruxelles).
    On applique un clustering par compatibilité de CP (comme
    check_duplicates en Partie 1) : deux objets restent dans le même groupe
    sauf si leurs CP sont tous deux connus et différents.

    Cas particulier "magasins" :
    si un groupe de doublons contient un objet avec
    operator="AS Watson Health & Beauty Benelux" (Kruidvat, ICI PARIS XL,
    Trekpleister...), il est mis à part dans une liste séparée plutôt que
    dans la liste générale — ces enseignes ont fréquemment plusieurs
    caisses/comptoirs mappés séparément à la même adresse.

    NB : un même objet éclaté via addr:housenumber="24;30" produit deux
    entrées différentes (numéros "24" et "30") dans osm_addresses : elles
    ne se percutent donc pas ici, sauf coïncidence improbable. On déduplique
    quand même par (osm_type, osm_id) au cas où un objet apparaîtrait
    plusieurs fois pour le même numéro.

    Retourne (duplicate_groups, store_duplicate_groups) : deux listes de
    dicts {'street', 'housenumber', 'objects': [adresses...]}.
    """
    member_postcode = member_postcode or {}

    groups = defaultdict(list)
    for addr in osm_addresses:
        key = (normalize(addr['street']), normalize(addr['housenumber']))
        groups[key].append(addr)

    duplicate_groups = []
    store_duplicate_groups = []

    for key, addrs in groups.items():
        # 1 entrée par objet distinct
        seen = {}
        for a in addrs:
            obj_key = (a['osm_type'], a['osm_id'])
            seen.setdefault(obj_key, a)
        distinct_addrs = list(seen.values())
        if len(distinct_addrs) < 2:
            continue

        # Sous-clustering par compatibilité de code postal (via membership
        # associatedStreet) : union sauf conflit CP connu et différent.
        n = len(distinct_addrs)
        parent = list(range(n))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(x, y):
            parent[find(x)] = find(y)

        postcodes = [
            member_postcode.get((a['osm_type'], a['osm_id']), '')
            for a in distinct_addrs
        ]
        for i in range(n):
            for j in range(i + 1, n):
                if not _values_conflict(postcodes[i], postcodes[j]):
                    union(i, j)

        clusters = defaultdict(list)
        for i in range(n):
            clusters[find(i)].append(distinct_addrs[i])

        for cluster in clusters.values():
            if len(cluster) < 2:
                continue
            group = {
                'street':      cluster[0]['street'],
                'housenumber': cluster[0]['housenumber'],
                'objects':     cluster,
            }
            is_watson = any(
                (a.get('operator') or '').strip() == WATSON_OPERATOR
                for a in cluster
            )
            if is_watson:
                store_duplicate_groups.append(group)
            else:
                duplicate_groups.append(group)

    return duplicate_groups, store_duplicate_groups


def write_duplicate_addresses_report(groups, output_path, title, intro_lines):
    today = date.today().isoformat()
    total_objects = sum(len(g['objects']) for g in groups)

    L = []
    L.append('=' * 72)
    L.append(title)
    L.append('Région de Bruxelles-Capitale')
    L.append('=' * 72)
    L.append(f'Date du rapport : {today}')
    L.append('')
    L.extend(intro_lines)
    L.append('')
    L.append(f'Total : {len(groups)} adresse(s) en doublon, '
              f'{total_objects} objets OSM concernés')
    L.append('')

    groups_sorted = sorted(
        groups, key=lambda g: (normalize(g['street']), normalize(g['housenumber']))
    )
    for g in groups_sorted:
        addrs = g['objects']
        coords = [(a['lat'], a['lon']) for a in addrs]
        max_dist = 0.0
        for i in range(len(coords)):
            for j in range(i + 1, len(coords)):
                d = _haversine_m(*coords[i], *coords[j])
                max_dist = max(max_dist, d)

        L.append('-' * 72)
        L.append(f'{g["street"]} {g["housenumber"]}  '
                  f'({len(addrs)} objets, distance max {max_dist:.0f} m)')
        for a in sorted(addrs, key=lambda x: (x['osm_type'], x['osm_id'])):
            ref = f'{a["osm_type"]}/{a["osm_id"]}'
            osm_url = f'https://www.openstreetmap.org/{a["osm_type"]}/{a["osm_id"]}'
            op = f'  operator={a["operator"]}' if a.get('operator') else ''
            L.append(f'    {ref:<14} lat={a["lat"]:.6f} lon={a["lon"]:.6f}  {osm_url}{op}')
        L.append('')

    L.append('=' * 72)
    L.append('FIN DU RAPPORT')
    L.append('=' * 72)

    with open(output_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(L))

    print(f'[OK] Rapport écrit : {output_path}')


def build_report(mismatches, no_postal_zone, stats, best_date):
    today = date.today().isoformat()
    L = []
    L.append('=' * 72)
    L.append('RAPPORT DE COMPARAISON DES CODES POSTAUX PAR ADRESSE')
    L.append('Région de Bruxelles-Capitale — BeSt Address vs OpenStreetMap')
    L.append('=' * 72)
    L.append(f'Date du rapport      : {today}')
    L.append(f'Source BeSt (GPKG)   : publication {best_date}')
    L.append(f'Source OSM (PBF)     : {OSM_PBF_URL}')
    L.append(f'Polygone Région      : {BOUNDARY_POLY_URL}')
    L.append('')

    L.append('RÉSUMÉ')
    L.append('-' * 40)
    L.append(f'  Codes postaux dans BeSt (whitelist)  : {stats["best_postal_codes"]:>6}')
    L.append(f'  Polygones CP OSM gardés              : {stats["osm_postal_codes"]:>6}')
    L.append('')
    L.append(f'  Adresses OSM trouvées dans le PBF    : {stats["total_pbf"]:>6}')
    L.append(f'    └─ issues d\'un addr:housenumber    : {stats["multi_housenumber"]:>6}')
    L.append(f'       multi ("24;30" → 24 + 30)')
    L.append(f'    └─ dans le buffer (hors région)    : {stats["outside_region"]:>6}')
    L.append(f'  Adresses OSM analysées (intra-RBC)   : {stats["total"]:>6}')
    L.append(f'    Hors zone boundary=postal_code OSM : {stats["no_postal_zone"]:>6}')
    L.append(f'    CP OSM ≠ CP BeSt (à vérifier)      : {stats["mismatches"]:>6}')
    L.append(f'    CP OSM = CP BeSt (OK)              : {stats["ok"]:>6}')
    L.append('')

    L.append('CP À VÉRIFIER : CP CALCULÉ OSM ≠ CP BeSt')
    L.append('-' * 40)
    if mismatches:
        L.append(f'  {"OSM ref":<22} {"Rue":<33} {"N°":<8} {"CP OSM":<8} {"CP BeSt"}')
        L.append(f'  {"-"*20:<22} {"-"*31:<33} {"-"*6:<8} {"-"*6:<8} {"-"*7}')
        for m in sorted(mismatches, key=lambda x: (x['cp_osm'], x['street'])):
            ref = f'{m["osm_type"]}/{m["osm_id"]}'
            L.append(f'  {ref:<22} {m["street"][:31]:<33} {m["housenumber"]:<8} '
                     f'{m["cp_osm"]:<8} {m["cp_best"]}')
    else:
        L.append('  (aucun mismatch)')
    L.append('')

    L.append('ADRESSES OSM HORS ZONE boundary=postal_code')
    L.append('-' * 40)
    if no_postal_zone:
        L.append(f'  {"OSM ref":<22} {"Rue":<33} {"N°":<8} {"CP BeSt"}')
        L.append(f'  {"-"*20:<22} {"-"*31:<33} {"-"*6:<8} {"-"*7}')
        for a in sorted(no_postal_zone, key=lambda x: x['street']):
            ref = f'{a["osm_type"]}/{a["osm_id"]}'
            L.append(f'  {ref:<22} {a["street"][:31]:<33} {a["housenumber"]:<8} '
                     f'{a.get("cp_best","?")}')
    else:
        L.append('  (aucune)')
    L.append('')

    L.append('=' * 72)
    L.append('FIN DU RAPPORT')
    L.append('=' * 72)
    return '\n'.join(L)


def run_postal_code_check(pbf_path, member_postcode=None, region_poly=None):
    # 1. GPKG BeSt
    existing_gpkg = sorted(
        glob.glob('BeStBrussels_31370_GPKG_04000*.gpkg') +
        glob.glob('**/*.gpkg'),
        reverse=True
    )
    best_date = 'inconnue'

    if existing_gpkg:
        gpkg_path = existing_gpkg[0]
        print(f'[INFO] GPKG déjà présent : {gpkg_path}')
        m = re.search(r'(\d{8})', gpkg_path)
        if m:
            d = m.group(1)
            best_date = f'{d[:4]}-{d[4:6]}-{d[6:]}'
    else:
        latest_dt, latest_url = find_latest_best_gpkg_url()
        best_date = str(latest_dt)
        zip_name = os.path.basename(latest_url)
        if not os.path.isfile(zip_name):
            download(latest_url, zip_name)
        gpkg_path = extract_gpkg(zip_name)

    # 2. Index spatial BeSt + whitelist dynamique des CP légitimes
    best_tree, best_lons, best_lats, best_norm_nbrs, best_postcodes, \
        brussels_postal_codes = load_best_spatial_index(gpkg_path)

    # 3. Polygones postal_code OSM (bruts, avant filtrage région)
    postal_polygons_raw, relation_ids = build_postal_polygons(pbf_path)

    # 4. Polygone officiel de la Région de Bruxelles-Capitale
    #    (réutilisé depuis la Partie 1 si déjà calculé, sinon recalculé ici)
    if region_poly is None:
        region_poly = fetch_region_polygon()
    region_prep = prep(region_poly)

    # 5. Filtrer les polygones CP : whitelist (BeSt) + clip à la Région
    postal_polygons = filter_postal_polygons_to_region(
        postal_polygons_raw, region_poly, brussels_postal_codes)

    # 5bis. Export GeoJSON debug
    export_postal_polygons_geojson(postal_polygons, relation_ids,
                                   region_poly=region_poly)

    # 6. Adresses OSM (toutes, y compris celles du buffer)
    osm_addresses_all = load_osm_addresses(pbf_path)

    # 6bis. Ne garder que les adresses strictement dans la Région
    print('[REGION] Filtrage des adresses (élimination du buffer du PBF)...',
          flush=True)
    osm_addresses  = []
    outside_region = []
    for addr in osm_addresses_all:
        if region_prep.covers(Point(addr['lon'], addr['lat'])):
            osm_addresses.append(addr)
        else:
            outside_region.append(addr)
    print(f'[REGION] {len(osm_addresses)}/{len(osm_addresses_all)} adresses '
          f'gardées ({len(outside_region)} dans le buffer)', flush=True)

    # 6ter. Doublons d'adresses OSM (même rue+numéro, ≥2 objets distincts,
    #       CP compatibles via associatedStreet ; magasins Watson à part)
    print('[DUPLICATES] Recherche des adresses en doublon dans OSM...',
          flush=True)
    duplicate_groups, store_duplicate_groups = check_duplicate_osm_addresses(
        osm_addresses, member_postcode=member_postcode)
    dup_objects = sum(len(g['objects']) for g in duplicate_groups)
    store_dup_objects = sum(len(g['objects']) for g in store_duplicate_groups)
    print(f'[DUPLICATES] {len(duplicate_groups)} adresses en doublon '
          f'({dup_objects} objets OSM concernés)', flush=True)
    print(f'[DUPLICATES] {len(store_duplicate_groups)} doublons magasins '
          f'{WATSON_OPERATOR!r} ({store_dup_objects} objets OSM concernés)',
          flush=True)

    dup_output_file = f'osm_duplicate_addresses_report_{date.today().isoformat()}.txt'
    write_duplicate_addresses_report(
        duplicate_groups, dup_output_file,
        title='RAPPORT DES ADRESSES OSM EN DOUBLON',
        intro_lines=[
            'Adresses (addr:street + addr:housenumber, normalisés) portées',
            'par 2+ objets OSM distincts (node/way).',
            '',
            'Exclu : les paires dont les deux objets sont membres de',
            'relations associatedStreet avec des addr:postcode connus et',
            'différents.',
        ],
    )

    store_dup_output_file = (
        f'osm_duplicate_addresses_stores_report_{date.today().isoformat()}.txt')
    write_duplicate_addresses_report(
        store_duplicate_groups, store_dup_output_file,
        title=f'RAPPORT DES DOUBLONS MAGASINS ({WATSON_OPERATOR})',
        intro_lines=[
            f'Doublons impliquant un objet avec operator='
            f'"{WATSON_OPERATOR}".',
        ],
    )

    # 7. Analyse
    print('[ANALYSE] Calcul spatial et comparaison CP...', flush=True)
    prepared_cache = {}
    mismatches     = []
    no_postal_zone = []
    not_in_best_count = 0
    ok_count       = 0

    for i, addr in enumerate(osm_addresses):
        if i % 10000 == 0:
            print(f'[ANALYSE]   {i}/{len(osm_addresses)}', flush=True)
        cp_osm = find_postal_code(addr['lon'], addr['lat'],
                                   postal_polygons, prepared_cache)
        norm_nbr = normalize(addr['housenumber'])
        cp_best = lookup_best_zipcode(
            addr['lon'], addr['lat'], norm_nbr,
            best_tree, best_lons, best_lats, best_norm_nbrs, best_postcodes
        )
        addr['cp_osm']  = cp_osm
        addr['cp_best'] = cp_best

        if cp_osm is None:
            no_postal_zone.append(addr)
            continue
        if cp_best is None:
            not_in_best_count += 1
            continue
        if cp_osm != cp_best:
            mismatches.append(addr)
        else:
            ok_count += 1

    print(f'[ANALYSE]   {len(osm_addresses)}/{len(osm_addresses)}', flush=True)
    print(f'[ANALYSE] Terminé. {not_in_best_count} adresses ignorées '
          f'(rue+numéro absent de BeSt — couvert par un autre rapport).',
          flush=True)

    multi_count = sum(1 for a in osm_addresses_all if a.get('housenumber_raw'))

    stats = {
        'best_postal_codes': len(brussels_postal_codes),
        'osm_postal_codes':  len(postal_polygons),
        'total_pbf':         len(osm_addresses_all),
        'multi_housenumber': multi_count,
        'outside_region':    len(outside_region),
        'total':             len(osm_addresses),
        'no_postal_zone':    len(no_postal_zone),
        'mismatches':        len(mismatches),
        'ok':                ok_count,
    }

    report = build_report(
        mismatches=mismatches,
        no_postal_zone=no_postal_zone,
        stats=stats,
        best_date=best_date,
    )

    output_file = f'postal_code_report_{date.today().isoformat()}.txt'
    with open(output_file, 'w', encoding='utf-8') as f:
        f.write(report)

    print(f'\n[OK] Rapport écrit : {output_file}')


# ===========================================================================
# MAIN
# ===========================================================================

def main():
    pbf_path = sys.argv[1] if len(sys.argv) > 1 else OSM_PBF_FILE

    print(f'[START] {datetime.now().isoformat(timespec="seconds")}', flush=True)
    print(f'[START] Python {sys.version.split()[0]}, cwd={os.getcwd()}', flush=True)

    if not os.path.isfile(pbf_path):
        download(OSM_PBF_URL, pbf_path)
    else:
        print(f'[INFO] PBF déjà présent : {pbf_path}')

    print('\n========== PARTIE 1 : associatedStreet ==========\n', flush=True)
    member_postcode, region_poly = run_associated_streets_check(pbf_path)

    print('\n========== PARTIE 2 : codes postaux ==========\n', flush=True)
    run_postal_code_check(pbf_path, member_postcode=member_postcode,
                          region_poly=region_poly)


if __name__ == '__main__':
    main()

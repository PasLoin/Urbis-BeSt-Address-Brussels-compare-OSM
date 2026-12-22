# Changelog

## 2026-12-22

### Ajouté

- **Normalisation des noms de rue** - `œ` est assimilé à `oe`

## 2026-11-18

### Ajouté

- **Export des adresses absentes d'UrbIS** - Les adresses présentes dans OSM mais absentes d'UrbIS sont publiées chaque jour dans la release `data-latest` en CSV (`osm-absent-urbis.csv`) et en GeoPackage (`osm-absent-urbis.gpkg`, EPSG:31370), avec le statut, la note OSM, l'identifiant de l'objet OSM et le lien vers osm.org (#33).

### Corrigé

- **Adresses absentes d'UrbIS comptées deux fois dans les statistiques**

## 2026-11-13

### Accessibilité

- **WCAG 2.1 AA, première étape** - Contrastes des petits textes et des boutons corrigés, focus visible partout, adresses ouvrables au clavier (Entrée sur la carte), sélection lasso au clavier, recherche en combobox ARIA (la liste se ferme quand le focus en sort), annonces pour les lecteurs d'écran, titre `h1` masqué et zones `main`, `nav` et `aside`. Détails et limites connues dans [ACCESSIBILITY.md](ACCESSIBILITY.md).
- **Tests** - `tests/test_accessibility.py` (Playwright + axe-core) bloque les régressions sur ces critères et signale le reste en avertissement.

## 2026-11-07

### Ajouté

- **Traduction** - L'application est désormais disponible en français, néerlandais et anglais.
- **Refonte complète du déploiement** - Utilisation d'un moteur de template pour générer le HTML servi sur la page github.io, déploiement en deux phases avec CI entre les deux (Data -> Site).
  
## 2026-10-30

### Ajouté

- **Fond de Carte** - ZinnekeTiles (legacy sans poi et tram/metro) + ZinekeTiles Noir & Blanc en plus de Osm Carto

## 2026-06-23
 
### Ajouté
 
- **Widget de recherche d'adresses** - Bouton loupe replié positionné sous l'outil lasso (top left). Un clic déplie un champ de saisie. Deux sources sélectionnables via un toggle `[OSM] [UrbIS]` intégré dans la barre :
  - **Mode OSM** : recherche instantanée  dans un index local `search-index.json` généré au build depuis le PBF Bruxelles. Supporte la saisie partielle (`Rue Roya ...`) et la recherche par numéro (`Rue Royale 80`). Navigation clavier ↑↓ Entrée Échap.
  - **Mode UrbIS** : appel à l'API officielle Brussels BeSt Geocoding (`searchStreetName` pour les rues, `searchAddress` pour rue + numéro) déclenché uniquement sur Entrée — pas sur frappe, l'API n'étant pas conçue pour l'autocomplétion keystroke-by-keystroke.
  - Résultat sélectionné : marker rouge sur la carte + popup + `flyTo` zoom 18.
  - Badge source (`OSM` vert / `UrbIS` bleu) affiché sur chaque suggestion.
  - Mise en surbrillance de la partie de texte correspondant à la saisie.
  - Fermeture automatique du dropdown au clic sur la carte ou à Échap.


## 2026-05-03

### Ajouté

- **Adresses absentes d'UrbIS** - Détection inversée : les adresses présentes dans OSM mais absentes du jeu de données UrbIS sont désormais identifiées et affichées sur la carte. Deux sous-catégories : « à vérifier » (violet) et « vérifiée » (lorsque le tag `note` de l'objet OSM contient le mot *urbis*, insensible à la casse). Les points sont filtrés par la frontière de la Région de Bruxelles-Capitale (relation `54094`) pour exclure les adresses hors Région présentes dans le bbox du PBF. L'outil lasso exclut ces deux catégories de l'export `.osm` (#12).

## 2026-04-26

### Ajouté

- **Statistiques de couverture** - Le panneau de filtres affiche désormais le nombre total d'adresses UrbIS ainsi que la répartition par statut (présentes, manquantes, vérifiées absentes) avec pourcentages et barre de progression. Les compteurs sont calculés par le pipeline et enregistrés dans `version.json` (#9).
- **Panneau de filtres repliable** - Le panneau utilise un élément `<details>` natif, permettant de le replier d'un clic pour libérer de l'espace sur petit écran (#8).

## 2026-04-22

### Corrigé

- **Alias de rues pour `not:addr:*` / `was:addr:*`** - La vérification « vérifié absent » utilise désormais la liste étendue des variantes de noms de rues (incluant `official_name`, `alt_name`, etc.), comme c'est déjà le cas pour la détection `ok`. Corrige les faux « manquant » quand le nom OSM diffère du nom UrbIS (#6).

## 2026-04-19

### Ajouté

- **Support `was:addr:*`** - Les tags `was:addr:housenumber` / `was:addr:street` (utilisés sur les bâtiments démolis) sont désormais traités comme `not:addr:*`, marquant l'adresse comme « vérifiée absente » (#3).

## 2026-04-18

### Ajouté

- **Export OSM depuis le popup** - Chaque adresse affiche un bouton `⬇ .osm` qui génère un fichier XML prêt à être ouvert dans JOSM, contenant `addr:housenumber`, `addr:street` (bilingue FR - NL) et `ref:databrussels`.
- **INSPIRE ID cliquable** - L'identifiant dans le popup est un lien vers `databrussels.be/id/address/{id}` (nouvel onglet), avec un bouton de copie rapide dans le presse-papier.
- **Outil Lasso** - Bouton en haut à gauche de la carte permettant de dessiner un polygone de sélection (clic pour poser les points, double-clic ou clic droit pour terminer, Échap pour annuler). Les adresses contenues dans la zone sont comptées et exportables en un seul fichier `.osm`.


### Supprimé

- **Building ID** - Le champ `BU_ID` a été retiré du pipeline de génération des tuiles et du popup.

## 2026-02-25

- **Initial commit** - V0.1

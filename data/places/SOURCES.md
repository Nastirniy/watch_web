# Sources of the places data

Everything in this folder is data the server loads with `python -m app.backend.cli.places` (DEPLOYMENT.md,
"Places"). The files are plain gzip CSV, UTF-8, made by the tools in `tools/places/` on a development machine; the
server never reads the official XLSX and has no internet.

## katottg-2026-07-07.csv.gz: the codifier of administrative-territorial units

- What: the Codifier of administrative-territorial units and territories of territorial communities (KATOTTG), the
  edition of 07.07.2026, one row per unit: code, category letter, name, code of the parent unit. 31,744 rows:
  O 25, K 2, P 136, H 1,772, B 108, M 461, X 1,979, C 27,261.
- Source file: `kodifikator-07-07.xlsx`, listed on the page of the Ministry for Communities and Territories
  Development of Ukraine
  https://mininfra.gov.ua/diialnist/rozvytok-mistsevoho-samovriaduvannia/kodyfikator-administratyvno-terytorialnykh-odynyts-ta-terytorii-terytorialnykh-hromad
  and downloaded from
  https://mindev.gov.ua/storage/app/sites/1/uploaded-files/kodifikator-07-07.xlsx
- Act: order of the Ministry for Communities and Territories Development of Ukraine of 07.07.2026 No. 1321 "On
  approval of Changes to the Codifier of administrative-territorial units and territories of territorial
  communities" (the codifier itself: order of 26.11.2020 No. 290). The order number and date are what
  `cli places import --order 1321 --date 2026-07-07` records.
- Licence and attribution: the codifier is an official act of a Ukrainian ministry. The site that publishes it
  states that all its content is available under the Creative Commons Attribution 4.0 International licence
  (CC BY 4.0, https://creativecommons.org/licenses/by/4.0/) unless noted otherwise. Attribution: "Codifier of
  administrative-territorial units and territories of territorial communities, Ministry for Communities and
  Territories Development of Ukraine, order of 07.07.2026 No. 1321".
- The licence wording above (CC BY 4.0, from the publishing site's general statement) and the attribution line were
  accepted by the owner on 2026-12-13.
- Conversion: `python -m tools.places.convert_codifier kodifikator-07-07.xlsx katottg-2026-07-07.csv.gz`. Names are
  trimmed; the parent of a row is the nearest code to the left of its own in the sheet; Kyiv and Sevastopol, which
  repeat their code across the levels, are read once. Nothing else is changed: no name is transliterated and no
  row is added or left out.

sha256 kodifikator-07-07.xlsx: 5c5317759b2b90208e9b00338bc3db3c5e694272a166acf73f1543b3e18ecbea
sha256 katottg-2026-07-07.csv.gz: bc73522f589cc46db2cec9e7261cadce9befd64aed1f1520e07dee835cf29e08

## coordinates-2026-12.csv.gz: coordinates of settlements and city districts

- What: latitude and longitude (WGS 84, six decimals) of the settlements (categories M, X, C) and city districts
  (B) of the snapshot above that Wikidata has a coordinate for. Nothing else has coordinates: not an oblast, a
  raion, a hromada, and no post.
- Source: Wikidata (https://www.wikidata.org/), the KATOTTH ID property P9435 ("KATOTTH ID") joined to the
  coordinate location property P625, read through the query service https://query.wikidata.org/sparql on
  2026-12-13 by `python -m tools.places.wikidata_coordinates` (one query per oblast).
- Licence: Wikidata data is available under CC0 1.0 (public domain dedication,
  https://creativecommons.org/publicdomain/zero/1.0/); no attribution is required, it is given here anyway.
- Coverage: 29,524 of the 29,809 settlement and city district codes (99.0 percent) have a coordinate; 177 were left
  out because their Wikidata items disagree, 28 because their point is shared by codes of different hromadas (a
  placeholder point, not the place), the rest have none. Kyiv and Sevastopol are oblast-level places and have
  none of their own.
- Linked by hand (owner, 2026-12-13): nine districts of Kyiv have Wikidata items with a coordinate but no P9435, so
  `wikidata-links.csv` (code, Wikidata item, note) ties each code to its item; the same tool reads their P625 and
  applies the same rules. The file was rebuilt from the earlier one without asking every oblast again:
  `python -m tools.places.wikidata_coordinates katottg-2026-07-07.csv.gz coordinates-2026-12.csv.gz --base
  <the earlier coordinates-2026-12.csv.gz, sha256 51f75cb9...35d7> --links wikidata-links.csv` (2026-12-14). The
  source and the licence stay Wikidata, CC0. Two districts of Sevastopol have no coordinate and are not linked.
- A code is left out when its Wikidata items disagree by more than 0.001 degree or the point lies outside Ukraine's
  bounding box; nothing is guessed.
- OpenStreetMap `katotth` data is not used (ODbL, share-alike), and neither is the 2021 copy on data.gov.ua.

sha256 coordinates-2026-12.csv.gz: 86bc482635d90fdddc97f9de378ed6146392c11f384eb81479f81b4239944885

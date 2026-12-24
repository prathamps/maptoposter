# Map to Poster

Minimal map posters of any place, drawn from OpenStreetMap.

<p>
<img src="examples/venice.png" width="32%" alt="Venice in blueprint">
<img src="examples/san_francisco.png" width="32%" alt="San Francisco in sunset">
<img src="examples/mumbai.png" width="32%" alt="Mumbai in noir">
</p>

## Install

Python 3.11 or newer.

```bash
pip install -r requirements.txt
```

## Studio

```bash
python studio.py
```

Opens a page on your own machine. Search for a place, choose a theme, drag the map to frame it, and save.

## Command line

```bash
python create_map_poster.py "Venice, Italy" --distance 2200 --theme blueprint
```

| Option | Meaning | Default |
|---|---|---|
| `-d`, `--distance` | Metres from the centre to the nearest edge (500 to 30000) | 6000 |
| `-t`, `--theme` | Colour theme; see `--list-themes` | `japanese_ink` |
| `-s`, `--size` | `12x16`, `18x24`, `a4`, `a3`, `a2` | `12x16` |
| `-f`, `--format` | `png` (300 dpi), `svg`, `pdf` | `png` |
| `--center` | Centre on `LAT,LON` instead of the place's own centre | |
| `--title`, `--subtitle` | Replace the text | place, country |
| `-o`, `--output` | Where to save | `posters/` |

The original `--city` and `--country` flags still work.

**Choosing a distance.** 2000 m shows every alley of an old town, 6000 m suits most city centres, and 12000 m or more takes in a whole metropolis. Smaller roads drop out as the view widens.

**Waiting.** Maps come from free public servers, which are sometimes busy, so a new place can take a few minutes. Each map is saved in `cache/` with some extra area around it, so changing the theme, zooming in or nudging the centre is quick.

## Themes

Each theme is a small JSON file in `themes/`. Copy one to make your own:

```json
{
  "name": "Japanese Ink",
  "description": "Traditional ink wash inspired - minimalist with subtle red accent",
  "bg": "#FAF8F5",
  "text": "#2C2C2C",
  "water": "#E8E4E0",
  "parks": "#F0EDE8",
  "road_motorway": "#8B2500",
  "road_primary": "#4A4A4A",
  "road_secondary": "#6A6A6A",
  "road_tertiary": "#909090",
  "road_residential": "#B8B8B8"
}
```

## Development

`create_map_poster.py` finds, downloads and draws; `studio.py` serves `studio.html` on top of it. Run the tests with `python -m unittest`.

Map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), available under the ODbL. Keep the credit line on posters you share.

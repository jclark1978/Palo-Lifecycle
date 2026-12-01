# Palo-Lifecycle

Palo Alto Networks lifecycle dates for hardware and software, parsed from Palo Alto's
official End-of-Life pages into clean JSON and CSV. A GitHub Action refreshes both every
Monday and commits only when Palo Alto's data changes.

| Dataset | Source page | What it covers | Dates |
|---|---|---|---|
| `hardware` | [Hardware End-of-Life Dates](https://www.paloaltonetworks.com/services/support/end-of-life-announcements/hardware-end-of-life-dates) | PA-Series firewalls, chassis cards, Panorama M-Series, WF-500, Prisma SD-WAN ION, GP-100, drives and optics, plus fixed-license VM-Series models and LightCyber appliances from the summary page | End-of-Sale Date, End-of-Life Date, Last Supported OS (with its Standard and Extended Support end) |
| `software` | [End-of-Life Summary](https://www.paloaltonetworks.com/services/support/end-of-life-announcements/end-of-life-summary) | PAN-OS & Panorama, Panorama plugins, Prisma Access Cloud Services plugin, GlobalProtect App, Cortex XDR agent, Traps/ESM, Cortex XSOAR, Prisma SD-WAN, Prisma Browser, Prisma Cloud Compute, QRadar SaaS, and retired products | Release Date, End-of-Life Date; PAN-OS uses Standard and Extended Support; GlobalProtect adds End-of-Engineering |

## Layout

```
data/
  index.json                           start here: the two datasets and their index files
  hardware/
    index.json                         families, files, model lookup, filed_elsewhere
    by-family/<Family>.json            PA-Series, Panorama-M-Series, Prisma-SD-WAN-ION, ...
    all.json, all.csv                  every hardware record
  software/
    index.json                         products, Palo Alto's milestone names, aliases, files
    by-product/<Product>.json          every version of one product (PAN-OS-Panorama.json, ...)
    by-product/Prisma-Browser/<range>.json   split by major version (weekly builds)
    all.json, all.csv
scripts/parse_palo.py                  the parser (Python standard library only)
```

Any file over 40,000 characters is split (hardware by model range, software by major
version) so an agent can read it in one fetch.

## Record fields

**Hardware**: `family`, `item` (as Palo Alto lists it), `models`, `part_numbers`,
`end_of_sale`, `end_of_life`, `last_supported_os`, `lso_standard_support_end`,
`lso_extended_support_end`, `replacement`, `notes`, `source_page`

**Software**: `section`, `product`, `version`, `qualifier`, `release`, `end_of_engineering`,
`end_of_standard_support`, `end_of_extended_support`, `end_of_hotfixes`, `end_of_support`,
`end_of_life`, `status_text`, `notes`

Dates are `YYYY-MM-DD`. Missing values are `null` in JSON and empty in CSV. Month-only dates
("June 2026") and non-dates ("Latest", "Active - No EoL", "TBD") are `null`, with Palo Alto's
text kept in `status_text` or `notes`. Footnotes from the page are attached to the rows they
mark. Palo Alto's own data errors (a plugin release dated before the previous one, two
versions marked "Latest") are kept as published.

## Notes for AI agents

- Raw URLs: `https://raw.githubusercontent.com/jclark1978/Palo-Lifecycle/main/data/<path>`
- Read `data/index.json`, then the dataset's `index.json`, then only the one file it points
  to. Don't load `all.json` for a lookup.
- **Hardware:** look the model or part number up in `lookup` in `hardware/index.json`
  (`PA-3220`, `PA-440`, `PAN-PA-440`, `M-200`, `ION 3000`). Palo Alto lists a series in one
  row, and every model in it shares the row's dates. If a name has more than one entry
  (`M-100` is a Panorama appliance and a LightCyber appliance), ask which one.
  `filed_elsewhere` lists names filed under a family their prefix doesn't suggest.
- **Last Supported OS** stays supported until the hardware's End-of-Life date, even after
  that release's general end date.
- **Software:** use `aliases` for shorthand (PAN-OS and Panorama share `PAN-OS & Panorama`).
  Granularity follows Palo Alto's page: PAN-OS, GlobalProtect, Cortex XDR agent, XSOAR and
  Prisma SD-WAN are per major.minor (PAN-OS 10.2.9 follows 10.2); Panorama plugins are per
  x.y.z; Prisma Browser is per build. `milestones` gives Palo Alto's name for each date field.
  `qualifier` separates variants (Cortex XDR `CE`, PAN-OS `VM-Series only`).
- **Not found:** search the dataset's `all.csv` before saying an item isn't listed.
  With a shell: `curl -fsSL <raw URL>/hardware/all.csv | grep -i "<term>"`.
  If it's still missing, it isn't in Palo Alto's published EOL list. Don't conclude anything
  about its status, and don't estimate dates; confirm with Palo Alto.
- Status isn't stored. Compare the dates to today's date.
- `data_updated` is the date the data last changed. Prisma Browser adds builds most weeks,
  so a date more than three weeks old usually means the refresh has stopped.
- If Palo Alto lists the same item twice, the more complete record is kept and the merge is
  noted in that run's change summary.

## Schedule

`.github/workflows/update-palo.yml` runs every Monday at 10:23 UTC and can be started by
hand from the Actions tab (**Run workflow**). Each run lists new, changed and removed items
per dataset on the run page and in the commit message. If either page parses to far fewer
records than expected, or PAN-OS, GlobalProtect or Cortex XDR go missing, the run fails
without touching the data.

## Run locally

```bash
python3 scripts/parse_palo.py                        # fetch both pages
python3 scripts/parse_palo.py --input-dir saved/     # parse hardware.html and software.html from a folder
```

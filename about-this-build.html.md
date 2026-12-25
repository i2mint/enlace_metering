# About this build

This documentation was built on **2026-12-25 21:46 UTC** from commit 8cbacb9 on branch main, for **enlace_metering 0.0.1** (from pyproject.toml).

#### NOTE
Nothing suggests a mismatch: the tree was clean at the commit above, and the documented version is the one on PyPI.

## Source

|                     |                                           |
|---------------------|-------------------------------------------|
| Commit              | 8cbacb978afd013fbdec13ead71e2331a562f6c7  |
| Branch              | main                                      |
| Tags at this commit | none                                      |
| Working tree        | clean                                     |
| Remote              | https://github.com/i2mint/enlace_metering |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | i2mint/enlace_metering                                                        |
| Run          | 51852457908                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 8cbacb978afd013fbdec13ead71e2331a562f6c7 (in the history of the built commit) |

## Tools

|          |         |
|----------|---------|
| epythet  | 0.2.32  |
| Sphinx   | 9.1.1   |
| docutils | 0.22.4  |
| Python   | 3.12.16 |

## Configuration as resolved

|               |                                         |
|---------------|-----------------------------------------|
| theme         | auto (Sphinx theme pydata_sphinx_theme) |
| accent        | #604597                                 |
| api_generator | autosummary                             |
| ignore        | tests/, scrap/, examples/               |
| agent_outputs | true                                    |
| aggregates    | md                                      |
| ai_artifacts  | true                                    |

## Package on PyPI

enlace_metering is not on PyPI.

## Reproduce

```bash
git clone https://github.com/i2mint/enlace_metering && cd enlace_metering
git checkout 8cbacb978afd013fbdec13ead71e2331a562f6c7
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).

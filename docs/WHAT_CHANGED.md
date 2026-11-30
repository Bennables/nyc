# NYC Transit - What Changed

A log of the changes to the system and its documentation, newest first.
Each version links to a short file listing the specific changes made in it.
The current design is in [DESIGN.md](DESIGN.md).
The full design at an earlier version can be viewed from git with the command given in that version's file.

| Version | Date       | Kind   | What changed                                     | Commits                                                                     | Details                           |
| ------- | ---------- | ------ | ------------------------------------------------ | --------------------------------------------------------------------------- | --------------------------------- |
| 0.5.2   | 2026-11-30 | system | one message for a connection on the edge | `be53a8b` | [v0.5.2.md](versions/v0.5.2.md)   |
| 0.5.1   | 2026-11-30 | system | changing trains in a station uses the MTA's time | `6193bd8` | [v0.5.1.md](versions/v0.5.1.md)   |
| 0.5.0   | 2026-11-25 | system | commutes: sign in, save one, get a text when it is at risk | `2f37fc1`, `773e94d`, `5e90bb6`, `19b4f3a`, `cc853d6`, `13a80dc`, `80efaf4`, `2f6570b` | [v0.5.0.md](versions/v0.5.0.md)   |
| 0.4.1   | 2026-11-18 | system | train direction, following a train, stream log   | `c6c0464`, `c2caf32`                                                        | [v0.4.1.md](versions/v0.4.1.md)   |
| 0.4.0   | 2026-11-18 | system | live subway trains on the map                    | `f2dc299`, `89374a8`, `cbfe971`, `95d7b6a`, `bbd93ed`, `d6a5e15`, `e5901d8` | [v0.4.0.md](versions/v0.4.0.md)   |
| 0.3.4   | 2026-11-18 | system | a script downloads the feeds                     | `e0b96ac`, `c006b9e`                                                        | [v0.3.4.md](versions/v0.3.4.md)   |
| 0.3.3   | 2026-11-18 | system | the frontend is split into chunks                | `b024e88`, `40d4991`                                                        | [v0.3.3.md](versions/v0.3.3.md)   |
| 0.3.2   | 2026-11-18 | system | bus stop cells load in one batch                 | `886087f`, `8adedf5`, `785a31f`                                             | [v0.3.2.md](versions/v0.3.2.md)   |
| 0.3.1   | 2026-11-17 | system | opening a bus group loads all its lines          | `7f6229e`, `218852d`, `8f8a286`                                             | [v0.3.1.md](versions/v0.3.1.md)   |
| 0.3.0   | 2026-11-17 | system | bus data loads on request                        | `9dbb5cd`                                                                   | [v0.3.0.md](versions/v0.3.0.md)   |
| 0.2.10  | 2026-11-17 | system | complete example env files                       | `c51d027`                                                                   | [v0.2.10.md](versions/v0.2.10.md) |
| 0.2.9   | 2026-11-17 | docs   | tables aligned                                   | `7af0876`                                                                   | [v0.2.9.md](versions/v0.2.9.md)   |
| 0.2.8   | 2026-11-17 | docs   | versions hold specific changes, not full designs | `9dc1a3b`                                                                   | [v0.2.8.md](versions/v0.2.8.md)   |
| 0.2.7   | 2026-11-17 | docs   | documentation split by purpose                   | `02b18e7`, `0ab8ae6`                                                        | [v0.2.7.md](versions/v0.2.7.md)   |
| 0.2.6   | 2026-11-16 | docs   | CARTO commercial and non-commercial definitions  | `4dc6e15`                                                                   | [v0.2.6.md](versions/v0.2.6.md)   |
| 0.2.5   | 2026-11-16 | docs   | CARTO usage terms and tile loading               | `9dc1d97`                                                                   | [v0.2.5.md](versions/v0.2.5.md)   |
| 0.2.4   | 2026-11-16 | system | no duplicate data load                           | `bccbc41`, `0f3580c`                                                        | [v0.2.4.md](versions/v0.2.4.md)   |
| 0.2.3   | 2026-11-16 | system | a simpler basemap                                | `7ea716e`, `2cabe3d`                                                        | [v0.2.3.md](versions/v0.2.3.md)   |
| 0.2.2   | 2026-11-16 | system | the subway group is collapsible                  | `5e0b923`, `b849825`                                                        | [v0.2.2.md](versions/v0.2.2.md)   |
| 0.2.1   | 2026-11-16 | docs   | bus color toning documented, history added       | `c914d04`                                                                   | [v0.2.1.md](versions/v0.2.1.md)   |
| 0.2.0   | 2026-11-16 | system | all bus feeds loaded                             | `00f72af`, `8500cbe`, `fb1882e`                                             | [v0.2.0.md](versions/v0.2.0.md)   |
| 0.1.1   | 2026-11-16 | docs   | data sources and borough feed analysis           | `2d54078`, `40eaba1`                                                        | [v0.1.1.md](versions/v0.1.1.md)   |
| 0.1.0   | 2026-11-16 | first  | first version                                    | `67b777b`                                                                   | [v0.1.0.md](versions/v0.1.0.md)   |

Kind: "system" changed how the app works, "docs" changed only the documents.

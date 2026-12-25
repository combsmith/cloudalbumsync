# `pmset` samples

**Every sample in this directory is hand-written. None was captured from a Mac.**
They follow the documented `pmset` output layout; the battery ids and percentages are made up.

| File | Command | Represents |
| --- | --- | --- |
| `batt_ac.txt` | `pmset -g batt` | Laptop on AC power |
| `batt_battery.txt` | `pmset -g batt` | Laptop on battery power |
| `batt_desktop.txt` | `pmset -g batt` | Desktop Mac without a battery |
| `batt_unrecognized.txt` | `pmset -g batt` | Power source name that the parser does not know |
| `settings_lowpowermode_on.txt`, `settings_lowpowermode_off.txt` | `pmset -g` | `lowpowermode` key set to 1 and 0 |
| `settings_powermode_automatic.txt`, `settings_powermode_low.txt`, `settings_powermode_high.txt` | `pmset -g` | `powermode` key set to 0, 1 and 2 |
| `settings_no_key.txt` | `pmset -g` | Neither key present |
| `unrecognized.txt` | either | Text that is not a `pmset` report |

The `powermode` key comes from an analyst comment in discussion #8 and is not confirmed in real
`pmset` output. A later story checks both keys on real Macs; replace these
samples with captured output then, and update this file.

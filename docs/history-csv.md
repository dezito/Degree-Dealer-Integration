# The history as CSV

Degree Dealer can write what it has recorded about your house to files that a spreadsheet opens: one row per day and one
row per night. It only exports: a file cannot be read back into Degree Dealer.

## Export

Press **Export history (CSV)**: on the dashboard's *Settings* page under *Advanced*, or on the Degree Dealer device
(under *Diagnostic*). Only administrators can use it.

A notification shows a link to each file. The links work for an hour, for everyone who can see the notification, so they
are as private as your Home Assistant's notifications. When an automation presses the button there is no link: the
notification only names the files. They are always in the Home Assistant configuration folder too:

```text
degree_dealer_history/degree_dealer_<entry>_<date>_<time>_days.csv
degree_dealer_history/degree_dealer_<entry>_<date>_<time>_nights.csv
```

The 5 newest exports are kept, and all of them are removed together with the integration's entry. A file with no rows is
not written. When nothing has been recorded yet, or the files could not be written, you get a message that says so.

There are no names of rooms, people or devices in the files. The temperatures can still show when nobody was at home, so
look through the files before you share them.

## What is in them

Only what Degree Dealer has stored is exported, oldest first.

| File | Rows | How far back |
| --- | --- | --- |
| `_days` | Every day the heat meter or the temperatures are known of, not only the 60 days the dashboard shows | Up to 1100 days (about three years) |
| `_nights` | Every recorded night | The last 120 nights with a setback and the last 14 without |

Months are not stored: the dashboard adds up the days, and so can you (see [below](#an-example-the-saving-per-month)).

### The format

- The headers are in the language of the dashboard, with the unit in brackets. There is no row of totals.
- In English the columns are separated by a comma and the decimal sign is a point. In every other language it is a
  semicolon and a comma, as spreadsheets in those languages expect. There is no thousands separator.
- A day is `YYYY-MM-DD`, a time is `YYYY-MM-DD HH:MM` in your local time. Each time has a column with its UTC offset
  (`UTC+01:00`): when daylight saving ends the hour from 2 to 3 comes twice, and the offset tells which one it was.
- Temperatures are in the unit Home Assistant uses. Differences are in K, or in °F in a house in °F.
- **An empty cell is something that is not known. It is never written as 0**, and a 0 is a real 0.
- The file is UTF-8 with a byte order mark and Windows line ends. A text that a spreadsheet would take for a formula gets
  a `'` in front.

### The days

`DKK` stands for your Home Assistant's currency.

| Column | Unit | What it is | Empty when |
| --- | --- | --- | --- |
| Day | date | | never |
| Heat | kWh | The meter's heat that day | the meter has no value for the day (yet) |
| Cost at today's heat price | DKK | The heat × today's heat price. Degree Dealer does not store old prices | the heat is not known |
| Estimated cost without lowering | DKK | The cost plus the estimated saving | the saving in money is not known |
| Estimated saving | kWh | What the lower temperatures saved | it is not known, for example on a warm day or a day that was only recorded in part |
| Estimated saving | DKK | The same in money, less the return tariff that heating back up costs. Can be negative | as above, or the return tariff or the cooling time constant is missing |
| Saving estimated from | text | *measured room temperatures*, *hourly room temperatures* (from before the recorded states) or *rough estimate* (marked ≈ on the dashboard) | there is no estimate |
| Today's heat price | DKK/kWh | The price the costs are worked out with | the heat is not known |
| Outdoor temperature | °C | The day's mean | it was not recorded |
| Indoor temperature | °C | The day's mean over the rooms | it was not recorded |
| Setpoint, mean | °C | What the thermostats were set to on average | it is not known |
| Setpoint lowered by, while it was lowered | K | How far below the day temperature it was set in the time it was lowered, on average over the rooms that were lowered. It is not a mean of the day: 21 °C by day and 18 °C for 8 hours gives a mean setpoint of 20.00 and 3.00 here. 0: it was not lowered that day | the setpoint is not known |
| Setpoint assumed | yes/no | *Yes*: the thermostats' usual setpoints, not that day's | the setpoint is not known |
| Rooms below their day temperature, mean | K | How much colder than their day temperature the rooms were over the whole day | it is not known for the whole day |
| Rooms below their day temperature: estimated from hourly temperatures | yes/no | *Yes*: the column before is an estimate from the rooms' hourly temperatures (from before the recorded states). *No*: it was measured | the column before is empty |

The estimates are worked out with what is known about the house now, today's prices and today's return tariff. So the same
day can have slightly other numbers in a later export, as on the dashboard. A day whose saving is not known counts as
nothing saved in the dashboard's totals. The temperatures of a day that was only recorded in part (the first day, or a day
Home Assistant was stopped) are the mean of the part that was recorded.

### The nights

| Column | Unit | What it is | Empty when |
| --- | --- | --- | --- |
| Night | date | The day the night started | never |
| Night starts, Night ends | time | | not stored (a night from an older version) |
| Planned setback | K | The setback in the plan, when the model had worked out what it would do | there was no plan, the plan was no setback, or the model had not worked it out ([more](#an-empty-planned-setback)) |
| Setback | K | How far the setpoint was lowered. 0 is a night without a setback | the setpoint is not known |
| Lowest indoor temperature | °C | The lowest mean of the rooms | it was not recorded |
| Cooled by | K | From the start of the night to the lowest | it was not recorded |
| Outdoor temperature | °C | The night's mean | too much of the night is missing |
| Heating started | time | When the setpoint was raised again | it was not raised, or not seen |
| Warm again | time | When the rooms were back at their day temperature | they were not warm before the night's watch ended, or it was not seen |
| Warm in time | yes/no | Whether it was warm when it should be | the morning was not judged, for example because your own automation chose the time |
| Return rise | K | How much the return water got warmer while heating back up | it was not measured |
| Used for the learning | yes/no | | not stored |
| Why not used | text | *window or door open* or *data missing* | the night was used |

*Night starts*, *Night ends*, *Heating started* and *Warm again* each have a *UTC offset* column after them.

#### An empty planned setback

An empty *Planned setback* does not mean that there was no plan. The plan is stored together with what the model expected of
it, and the cell is empty when there is no such calculation:

- there was no plan for the night, for example a night from before Degree Dealer was set up;
- the plan was no setback, for example because it would not save enough or could not be heated up in time;
- the planned depth is not one the model works out, which it does in steps of half a degree (in °C): a night temperature you
  chose yourself can lie between them;
- the model could not work anything out yet, also when it was a test night;
- the times of the night were changed while it was running.

*Setback* shows what the setpoint was really lowered by.

## Open it in a spreadsheet

Double click the file. The columns and the letters are then right, as long as the spreadsheet (in Excel: Windows' regional
settings) uses the same separator and decimal sign as the dashboard's language.

If everything ends up in one column, or the numbers are read as texts or dates, the spreadsheet expects another separator
or decimal sign (for example Home Assistant in English and Excel in Danish). Import the file instead of opening it:

- **Excel**: *Data* → *From Text/CSV*. Choose *65001: Unicode (UTF-8)* and the delimiter, then *Transform Data* and set
  the type of the number columns with *Using Locale*.
- **LibreOffice Calc**: the import dialog has *Character set* (UTF-8), *Language* (the dashboard's) and *Separator*.
- **Google Sheets**: *File* → *Import*. The decimal sign follows *File* → *Settings* → *Locale*.

### An example: the saving per month

Open the `_days` file. The day is in column A, the heat in B and the estimated saving in money in F. Write the first day of
a month in a free cell, for example `2026-01-01` in Q2, and beside it:

```text
=SUMIFS(F:F, A:A, ">="&Q2, A:A, "<"&EDATE(Q2,1))
```

Use `;` between the arguments where your spreadsheet does. `B:B` instead of `F:F` gives the month's heat. The sums are the
dashboard's months, apart from the rounding of each day. A pivot table with the day grouped by month does the same.

A sum skips the empty cells. When a day has a saving in kWh (column E) but none in money (F), the sum of F is not the whole
month: the dashboard shows `-` for the money of such a month. This counts those days:

```text
=COUNTIFS(A:A, ">="&Q2, A:A, "<"&EDATE(Q2,1), E:E, "<>", F:F, "")
```

With 0 the sum in money covers every day with a known saving. With anything else, use the sum in kWh (`E:E`).

To compare days, do not fill the empty cells with 0: a mean over them would then be too low.

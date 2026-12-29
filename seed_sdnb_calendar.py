from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo
from database import academic_calendar

IST = ZoneInfo("Asia/Kolkata")

CALENDAR_DATA = [
    # December 2026 (Official working days: 24)
    ("01/12/2026", "Working", ""),
    ("02/12/2026", "Working", ""),
    ("03/12/2026", "Working", "College Reopens"),
    ("04/12/2026", "Working", ""),
    ("05/12/2026", "Working", ""),
    ("06/12/2026", "Holiday", "Sunday - Holiday"),
    ("07/12/2026", "Working", ""),
    ("08/12/2026", "Working", ""),
    ("09/12/2026", "Working", ""),
    ("10/12/2026", "Working", ""),
    ("11/12/2026", "Working", ""),
    ("12/12/2026", "Holiday", "Holiday"),
    ("13/12/2026", "Holiday", "Sunday - Holiday"),
    ("14/12/2026", "Working", ""),
    ("15/12/2026", "Working", ""),
    ("16/12/2026", "Working", ""),
    ("17/12/2026", "Working", ""),
    ("18/12/2026", "Working", ""),
    ("19/12/2026", "Working", ""),
    ("20/12/2026", "Holiday", "Sunday - Vaikunda Ekathesi"),
    ("21/12/2026", "Working", ""),
    ("22/12/2026", "Working", ""),
    ("23/12/2026", "Working", ""),
    ("24/12/2026", "Working", ""),
    ("25/12/2026", "Holiday", "Christmas – Holiday"),
    ("26/12/2026", "Holiday", "Holiday"),
    ("27/12/2026", "Holiday", "Sunday - Holiday"),
    ("28/12/2026", "Working", ""),
    ("29/12/2026", "Working", ""),
    ("30/12/2026", "Working", ""),
    ("31/12/2026", "Working", ""),
    # January 2027 (Official working days: 18)
    ("01/01/2027", "Holiday", "New Year's Day – Holiday"),
    ("02/01/2027", "Holiday", "Holiday"),
    ("03/01/2027", "Holiday", "Sunday - Holiday"),
    ("04/01/2027", "Working", ""),
    ("05/01/2027", "Working", ""),
    ("06/01/2027", "Working", ""),
    ("07/01/2027", "Working", ""),
    ("08/01/2027", "Working", ""),
    ("09/01/2027", "Working", "SANDHAI"),
    ("10/01/2027", "Holiday", "Sunday - Holiday"),
    ("11/01/2027", "Working", ""),
    ("12/01/2027", "Working", ""),
    ("13/01/2027", "Working", ""),
    ("14/01/2027", "Holiday", "Bhogi - Holiday"),
    ("15/01/2027", "Holiday", "Pongal - Holiday"),
    ("16/01/2027", "Holiday", "Thiruvalluvar Day – Holiday"),
    ("17/01/2027", "Holiday", "Uzhavar Day - Holiday"),
    ("18/01/2027", "Working", ""),
    ("19/01/2027", "Working", ""),
    ("20/01/2027", "Working", ""),
    ("21/01/2027", "Working", ""),
    ("22/01/2027", "Holiday", "Thai Poosam - Holiday"),
    ("23/01/2027", "Holiday", "Holiday"),
    ("24/01/2027", "Holiday", "Sunday - Holiday"),
    ("25/01/2027", "Working", ""),
    ("26/01/2027", "Holiday", "Republic Day - Holiday"),
    ("27/01/2027", "Working", "CAT I"),
    ("28/01/2027", "Working", "CAT I"),
    ("29/01/2027", "Working", "CAT I"),
    ("30/01/2027", "Working", "CAT I"),
    ("31/01/2027", "Holiday", "Sunday - Holiday"),
    # February 2027 (Official working days: 21)
    ("01/02/2027", "Working", "CAT I"),
    ("02/02/2027", "Working", ""),
    ("03/02/2027", "Working", ""),
    ("04/02/2027", "Working", ""),
    ("05/02/2027", "Working", ""),
    ("06/02/2027", "Working", ""),
    ("07/02/2027", "Holiday", "Sunday - Holiday"),
    ("08/02/2027", "Working", ""),
    ("09/02/2027", "Working", ""),
    ("10/02/2027", "Working", ""),
    ("11/02/2027", "Working", ""),
    ("12/02/2027", "Holiday", ""),
    ("13/02/2027", "Holiday", "Sports Day"),
    ("14/02/2027", "Holiday", "Sunday - Holiday"),
    ("15/02/2027", "Working", ""),
    ("16/02/2027", "Working", ""),
    ("17/02/2027", "Working", ""),
    ("18/02/2027", "Working", ""),
    ("19/02/2027", "Working", ""),
    ("20/02/2027", "Working", ""),
    ("21/02/2027", "Holiday", "Sunday - Holiday"),
    ("22/02/2027", "Working", ""),
    ("23/02/2027", "Working", ""),
    ("24/02/2027", "Working", ""),
    ("25/02/2027", "Working", ""),
    ("26/02/2027", "Working", "College Day"),
    ("27/02/2027", "Holiday", "Holiday"),
    ("28/02/2027", "Holiday", "Sunday - Holiday"),
    # March 2027 (Official working days: 23)
    ("01/03/2027", "Working", "CAT II"),
    ("02/03/2027", "Working", "CAT II"),
    ("03/03/2027", "Working", "CAT II"),
    ("04/03/2027", "Working", "CAT II"),
    ("05/03/2027", "Working", "CAT II"),
    ("06/03/2027", "Working", ""),
    ("07/03/2027", "Holiday", "Sunday - Holiday"),
    ("08/03/2027", "Working", ""),
    ("09/03/2027", "Working", ""),
    ("10/03/2027", "Holiday", "Ramzan- Holiday"),
    ("11/03/2027", "Working", "Conclave"),
    ("12/03/2027", "Working", "Conclave"),
    ("13/03/2027", "Holiday", "Holiday"),
    ("14/03/2027", "Holiday", "Sunday - Holiday"),
    ("15/03/2027", "Working", ""),
    ("16/03/2027", "Working", ""),
    ("17/03/2027", "Working", ""),
    ("18/03/2027", "Working", ""),
    ("19/03/2027", "Working", ""),
    ("20/03/2027", "Working", ""),
    ("21/03/2027", "Holiday", "Sunday - Holiday"),
    ("22/03/2027", "Working", "ESE – Practical Exam Begins"),
    ("23/03/2027", "Working", ""),
    ("24/03/2027", "Working", ""),
    ("25/03/2027", "Working", ""),
    ("26/03/2027", "Holiday", "Good Friday - Holiday"),
    ("27/03/2027", "Holiday", "Holiday"),
    ("28/03/2027", "Holiday", "Sunday - Holiday"),
    ("29/03/2027", "Working", ""),
    ("30/03/2027", "Working", ""),
    ("31/03/2027", "Working", ""),
    # April 2027 (Official working days: 21)
    ("01/04/2027", "Working", ""),
    ("02/04/2027", "Working", ""),
    ("03/04/2027", "Working", "ESE – Practical Exam Ends"),
    ("04/04/2027", "Holiday", "Sunday - Holiday"),
    ("05/04/2027", "Working", ""),
    ("06/04/2027", "Working", ""),
    ("07/04/2027", "Holiday", "Telugu New year- Holiday"),
    ("08/04/2027", "Working", ""),
    ("09/04/2027", "Working", "Last working day for students"),
    ("10/04/2027", "Holiday", "Holiday"),
    ("11/04/2027", "Holiday", "Sunday - Holiday"),
    ("12/04/2027", "Working", ""),
    ("13/04/2027", "Working", ""),
    ("14/04/2027", "Holiday", "Tamil New Year’s Day/ Dr.B.R.Ambedkar’s Birthday"),
    ("15/04/2027", "Working", "ESE – Theory Exam Begins"),
    ("16/04/2027", "Working", ""),
    ("17/04/2027", "Working", ""),
    ("18/04/2027", "Holiday", "Sunday - Holiday"),
    ("19/04/2027", "Holiday", "Mahavir Jayanthi- Holiday"),
    ("20/04/2027", "Working", ""),
    ("21/04/2027", "Working", ""),
    ("22/04/2027", "Working", ""),
    ("23/04/2027", "Working", ""),
    ("24/04/2027", "Holiday", "Holiday"),
    ("25/04/2027", "Holiday", "Sunday - Holiday"),
    ("26/04/2027", "Working", ""),
    ("27/04/2027", "Working", ""),
    ("28/04/2027", "Working", "ESE – Theory Exam Ends"),
    ("29/04/2027", "Working", ""),
    ("30/04/2027", "Working", ""),
]

def _category(status, desc):
    if status == "Holiday":
        return "holiday"
    d = desc.upper()
    if "CAT " in d or "ESE" in d or "EXAM" in d:
        return "exam"
    if "REOPENS" in d or "LAST WORKING DAY" in d:
        return "deadline"
    return "academic"

def run():
    now = datetime.now(timezone.utc)
    inserted, updated = 0, 0
    for date_str, status, desc in CALENDAR_DATA:
        dt_local = datetime.strptime(date_str, "%d/%m/%Y").replace(tzinfo=IST)
        start_utc = datetime.combine(dt_local.date(), time(0, 0), tzinfo=IST).astimezone(timezone.utc)
        end_utc = datetime.combine(dt_local.date(), time(23, 59), tzinfo=IST).astimezone(timezone.utc)
        title = desc if desc else ("Holiday" if status == "Holiday" else "Working Day")
        cat = _category(status, desc)
        res = academic_calendar.update_one(
            {"source": "sdnb_2026_2027", "date_str": date_str},
            {
                "$set": {
                    "title": title,
                    "category": cat,
                    "day_status": status,
                    "description": desc,
                    "start_at": start_utc,
                    "end_at": end_utc,
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "source": "sdnb_2026_2027",
                    "date_str": date_str,
                    "created_at": now,
                },
            },
            upsert=True,
        )
        if res.upserted_id:
            inserted += 1
        elif res.modified_count:
            updated += 1
    print(f"SDNB Calendar import complete: inserted={inserted}, updated={updated}, total={len(CALENDAR_DATA)}")

if __name__ == "__main__":
    run()

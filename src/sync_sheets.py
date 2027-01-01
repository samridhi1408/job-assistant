"""Insert newly tracked jobs at the top of a private Google Sheet."""

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from ingest import canonical_url
from job_tracker import IDENTITY, POSTED, ROW, listing_fields, tracker_sections

HEADERS = ["Posted", "Company", "Role", "Location", "Apply URL", "Status", "Notes"]
TAB = "Jobs"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
def tracker_rows(markdown):
    result = []
    for line_number, line in enumerate(markdown.splitlines(), 1):
        identity = IDENTITY.search(line)
        if identity is None:
            continue
        match = ROW.match(line)
        if match is None:
            raise ValueError(f"Could not read job tracker row {line_number}")
        checked, label, url = match.groups()
        url = canonical_url(url)
        date = POSTED.search(line)
        try:
            fields = listing_fields(label, url, identity[1])
        except ValueError as error:
            raise ValueError(f"Could not read job tracker row {line_number}: {error}") from None
        result.append([
            date[1][:10] if date else "", *fields, url,
            "Applied" if checked.lower() == "x" else "Not applied", "",
        ])
    return result


def sheet_url(value):
    if isinstance(value, str):
        match = re.match(r'^=HYPERLINK\("((?:[^"]|"")*)"\s*[,;]', value, re.I)
        if match:
            value = match[1].replace('""', '"')
    return canonical_url(value)


def sync_missing(session, spreadsheet_id, rows):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
        raise ValueError("Use the spreadsheet ID from the Google Sheets link")
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"
    values_url = base + "/values/" + quote(f"{TAB}!A1:G", safe="")
    response = session.get(values_url, params={"valueRenderOption": "FORMULA"}, timeout=30)
    response.raise_for_status()
    existing = response.json().get("values", [])
    if existing and [str(cell).strip() for cell in existing[0]] != HEADERS:
        raise ValueError("The Jobs tab header does not match the job tracker")
    known = set()
    for row in existing[1:]:
        if len(row) >= 5 and row[4]:
            try:
                known.add(sheet_url(row[4]))
            except (ValueError, TypeError, AttributeError):
                continue
    pending = []
    for row in rows:
        if row[4] not in known:
            pending.append(row)
            known.add(row[4])
    if not existing:
        response = session.put(
            values_url, params={"valueInputOption": "RAW"},
            json={"values": [HEADERS, *pending]}, timeout=45,
        )
        response.raise_for_status()
    elif pending:
        metadata = session.get(base, params={"fields": "sheets(properties(sheetId,title))"}, timeout=30)
        metadata.raise_for_status()
        sheet_id = next(
            sheet["properties"]["sheetId"] for sheet in metadata.json()["sheets"]
            if sheet["properties"]["title"] == TAB
        )
        body = {"requests": [
            {"insertDimension": {
                "range": {"sheetId": sheet_id, "dimension": "ROWS",
                          "startIndex": 1, "endIndex": 1 + len(pending)},
                "inheritFromBefore": False,
            }},
            {"updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": 1, "columnIndex": 0},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": cell}}
                                     for cell in row]} for row in pending],
                "fields": "userEnteredValue",
            }},
        ]}
        response = session.post(base + ":batchUpdate", json=body, timeout=45)
        response.raise_for_status()
    return len(pending)


ELIGIBILITY_HEADER = "Eligibility"
STATUS_COLORS = {
    "Not applied": {"red": 0.90, "green": 0.93, "blue": 0.97},
    "Saved": {"red": 0.91, "green": 0.88, "blue": 0.98},
    "Applied": {"red": 0.82, "green": 0.91, "blue": 1.0},
    "Interviewing": {"red": 1.0, "green": 0.91, "blue": 0.72},
    "Offer": {"red": 0.80, "green": 0.94, "blue": 0.83},
    "Rejected": {"red": 0.98, "green": 0.85, "blue": 0.85},
}


def sheet_layout_requests(sheet, existing, active_urls):
    sheet_id = sheet["properties"]["sheetId"]
    grid = sheet["properties"]["gridProperties"]
    row_count, column_count = grid["rowCount"], grid["columnCount"]
    header = existing[0] if existing else []
    if ((len(header) > 7 and header[7] not in ("", ELIGIBILITY_HEADER))
            or (len(header) <= 7 and any(len(row) > 7 and row[7] for row in existing[1:]))):
        raise ValueError("Column H already contains data. Keep it available for Eligibility.")

    def area(start_row, end_row, start_col, end_col):
        return {"sheetId": sheet_id, "startRowIndex": start_row, "endRowIndex": end_row,
                "startColumnIndex": start_col, "endColumnIndex": end_col}

    def repeat(start_row, end_row, start_col, end_col, formatting):
        return {"repeatCell": {
            "range": area(start_row, end_row, start_col, end_col),
            "cell": {"userEnteredFormat": formatting},
            "fields": ",".join("userEnteredFormat." + key for key in formatting),
        }}

    requests = []
    if column_count < 8:
        requests.append({"appendDimension": {"sheetId": sheet_id, "dimension": "COLUMNS",
                                              "length": 8 - column_count}})
        column_count = 8

    labels = [ELIGIBILITY_HEADER]
    for row in existing[1:]:
        if len(row) < 5 or not row[4]:
            labels.append("")
            continue
        try:
            active = sheet_url(row[4]) in active_urls
        except (ValueError, TypeError, AttributeError):
            active = False
        labels.append("Entry-level" if active else "Archived")

    # Keep each application URL in a native hyperlink formula. Only convert
    # plain valid URLs, preserving existing user formulas and links.
    link_rows = []
    link_start = 0
    for index, row in enumerate(existing[1:] + [[]], 1):
        url = row[4] if len(row) > 4 else ""
        if isinstance(url, str) and url.startswith("https://"):
            try:
                url = canonical_url(url)
            except ValueError:
                url = ""
            if url:
                if not link_rows:
                    link_start = index
                formula = '=HYPERLINK("' + url.replace('"', '""') + '","Apply ↗")'
                link_rows.append({"values": [{"userEnteredValue": {"formulaValue": formula}}]})
                continue
        if link_rows:
            requests.append({"updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": link_start, "columnIndex": 4},
                "rows": link_rows, "fields": "userEnteredValue",
            }})
            link_rows = []

    requests.append({"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 7},
        "rows": [{"values": [{"userEnteredValue": {"stringValue": label}}]} for label in labels],
        "fields": "userEnteredValue",
    }})
    requests.append({"updateSheetProperties": {
        "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1,
                                                               "hideGridlines": True}},
        "fields": "gridProperties.frozenRowCount,gridProperties.hideGridlines",
    }})
    requests.append(repeat(0, 1, 0, 8, {
        "backgroundColor": {"red": 0.13, "green": 0.23, "blue": 0.35},
        "textFormat": {"fontFamily": "Arial", "fontSize": 11, "bold": True,
                       "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
        "verticalAlignment": "MIDDLE",
        "wrapStrategy": "CLIP",
    }))
    if row_count > 1:
        requests.append(repeat(1, row_count, 0, 8, {
            "verticalAlignment": "MIDDLE",
            "wrapStrategy": "WRAP",
        }))
        requests.append(repeat(1, row_count, 4, 5, {"wrapStrategy": "CLIP", "horizontalAlignment": "CENTER"}))
        requests.append({"setDataValidation": {
            "range": area(1, row_count, 5, 6),
            "rule": {
                "condition": {"type": "ONE_OF_LIST", "values": [
                    {"userEnteredValue": status} for status in STATUS_COLORS
                ]},
                "strict": False,
                "showCustomUi": True,
            },
        }})
    for index, width in enumerate((105, 200, 325, 225, 95, 125, 260, 115)):
        requests.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                      "startIndex": index, "endIndex": index + 1},
            "properties": {"pixelSize": width}, "fields": "pixelSize",
        }})
    requests.append({"updateDimensionProperties": {
        "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
        "properties": {"pixelSize": 36}, "fields": "pixelSize",
    }})
    if len(existing) > 1:
        requests.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "ROWS",
                      "startIndex": 1, "endIndex": len(existing)},
            "properties": {"pixelSize": 46}, "fields": "pixelSize",
        }})

    table = area(0, row_count, 0, 8)
    if not sheet.get("bandedRanges"):
        requests.append({"addBanding": {"bandedRange": {
            "range": table,
            "rowProperties": {
                "headerColor": {"red": 0.13, "green": 0.23, "blue": 0.35},
                "firstBandColor": {"red": 1, "green": 1, "blue": 1},
                "secondBandColor": {"red": 0.95, "green": 0.97, "blue": 0.99},
            },
        }}})
    existing_status_rules = {
        value.get("userEnteredValue")
        for rule in sheet.get("conditionalFormats", [])
        if rule.get("booleanRule", {}).get("condition", {}).get("type") == "TEXT_EQ"
        and any(r.get("startColumnIndex") == 5 and r.get("endColumnIndex") == 6
                for r in rule.get("ranges", []))
        for value in rule["booleanRule"]["condition"].get("values", [])
    }
    for status, color in STATUS_COLORS.items():
        if status not in existing_status_rules and row_count > 1:
            requests.append({"addConditionalFormatRule": {
                "index": 0,
                "rule": {"ranges": [area(1, row_count, 5, 6)],
                         "booleanRule": {"condition": {"type": "TEXT_EQ",
                                                      "values": [{"userEnteredValue": status}]},
                                         "format": {"backgroundColor": color, "textFormat": {"bold": True}}}},
            }})
    if len(existing) > 1:
        requests.append({"sortRange": {
            "range": area(1, len(existing), 0, column_count),
            "sortSpecs": [{"dimensionIndex": 0, "sortOrder": "DESCENDING"}],
        }})

    previous_filter = sheet.get("basicFilter", {})
    filter_spec = {"range": table}
    filter_eligibility = {"columnIndex": 7, "filterCriteria": {"hiddenValues": ["Archived"]}}
    if previous_filter.get("filterSpecs"):
        filter_spec["filterSpecs"] = [
            spec for spec in previous_filter["filterSpecs"] if spec.get("columnIndex") != 7
        ] + [filter_eligibility]
    else:
        filter_spec["criteria"] = {**previous_filter.get("criteria", {}),
                                   "7": filter_eligibility["filterCriteria"]}
    requests.append({"setBasicFilter": {"filter": filter_spec}})
    return requests


def format_sheet(session, spreadsheet_id, active_rows):
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"
    values_url = base + "/values/" + quote(f"{TAB}!A1:H", safe="")
    response = session.get(values_url, params={"valueRenderOption": "FORMULA"}, timeout=30)
    response.raise_for_status()
    existing = response.json().get("values", [])
    response = session.get(base, params={
        "fields": "sheets(properties(sheetId,title,gridProperties),basicFilter,bandedRanges,conditionalFormats)"
    }, timeout=30)
    response.raise_for_status()
    sheet = next(item for item in response.json()["sheets"] if item["properties"]["title"] == TAB)
    requests = sheet_layout_requests(sheet, existing, {row[4] for row in active_rows})
    response = session.post(base + ":batchUpdate", json={"requests": requests}, timeout=45)
    response.raise_for_status()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tracker", type=Path)
    args = parser.parse_args()
    spreadsheet_id = os.environ["JOB_SHEET_ID"]
    info = json.loads(os.environ["GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON"])
    credentials = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
    _, active, _ = tracker_sections(args.tracker.read_text(encoding="utf-8"))
    rows = tracker_rows("\n".join(active))
    with AuthorizedSession(credentials) as session:
        count = sync_missing(session, spreadsheet_id, rows)
        format_sheet(session, spreadsheet_id, rows)
    print(f"Added {count} jobs to Google Sheets")


if __name__ == "__main__":
    main()

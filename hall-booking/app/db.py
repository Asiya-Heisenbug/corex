"""MongoDB persistence for Hall Booking.

The route modules use a small SQL compatibility surface. This adapter keeps
their behavior unchanged while persisting every record in MongoDB.
"""
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import current_app, g
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError

_MONGO_MOCK_CLIENT = None


COLLECTIONS = {
    "blocks": "hall_blocks",
    "halls": "hall_halls",
    "users": "hall_users",
    "bookings": "hall_booking_requests",
    "notifications": "hall_notifications",
    "sso_nonces": "hall_sso_nonces",
    "password_reset_tokens": "hall_password_reset_tokens",
    "auth_throttles": "hall_auth_throttles",
    "notification_preferences": "hall_notification_preferences",
    "email_outbox": "hall_email_outbox",
    "notification_events": "hall_notification_events",
    "blocked_slots": "hall_blocked_slots",
    "audit_logs": "hall_audit_logs",
    "waitlist": "hall_waitlist",
    "seat_reservations": "hall_seat_reservations",
    "seat_assignments": "hall_seat_assignments",
}


class IntegrityError(Exception):
    pass


class Row(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


class Cursor:
    def __init__(self, rows=None, lastrowid=None, rowcount=0):
        self._rows = [Row(r) for r in (rows or [])]
        self.lastrowid = lastrowid
        self.rowcount = rowcount
        self._index = 0

    def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self):
        rows = self._rows[self._index:]
        self._index = len(self._rows)
        return rows

    def __iter__(self):
        return iter(self._rows)


def _table(name):
    return COLLECTIONS.get(name, f"hall_{name}")


def _defaults(table):
    now = _now().strftime("%Y-%m-%d %H:%M:%S")
    defaults = {
        "blocks": {"description": None, "is_active": 1, "status": "active"},
        "halls": {"type": "hall", "description": None, "is_active": 1,
                  "status": "active", "facilities": "[]", "photos": "[]",
                  "buffer_minutes": 0, "building": None, "floor": None,
                  "hall_code": None, "area_sqft": None,
                  "seating_arrangement": None, "special_instructions": None},
        "users": {"role": "user", "department": None, "phone": None,
                  "mentor_id": None, "corex_user_id": None,
                  "is_active": 1, "created_at": now,
                  "force_password_change": 0, "failed_login_attempts": 0,
                  "locked_until": None, "token_version": 0},
        "bookings": {"purpose": None, "attendees": None, "status": "PENDING_HOD",
                     "admin_remark": None, "cancel_reason": None,
                     "decided_by": None, "decided_at": None,
                     "cancelled_by": None, "cancelled_at": None,
                     "completed_at": None, "department": None,
                     "version": 1, "created_at": now, "updated_at": now,
                     "facilities_requested": "[]", "expires_at": None,
                     "series_id": None, "recurrence_rule": None},
        "notifications": {"booking_id": None, "link": None, "is_read": 0,
                          "read_at": None, "created_at": now},
        "password_reset_tokens": {"used_at": None, "created_at": now},
        "auth_throttles": {"attempts": 0, "locked_until": None, "updated_at": now},
        "notification_preferences": {"in_app": 1, "email": 1, "push": 0},
        "email_outbox": {"attempts": 0, "claimed_at": None,
                         "available_at": now, "sent_at": None, "created_at": now},
        "notification_events": {"sent_at": None},
        "blocked_slots": {"reason": None, "created_by": None, "created_at": now},
        "audit_logs": {"booking_id": None, "actor_id": None,
                       "details": None, "created_at": now},
        "waitlist": {"status": "waiting", "created_at": now},
        "seat_reservations": {"status": "confirmed", "created_at": now},
    }
    return defaults.get(table, {})


def _now():
    return datetime.now(timezone.utc)


def _parse_datetime(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    return value


def _sql_value(token, params, position):
    token = token.strip()
    if token == "?":
        value = params[position[0]]
        position[0] += 1
        return value
    if token.upper() == "NULL":
        return None
    if token.upper() == "TRUE":
        return True
    if token.upper() == "FALSE":
        return False
    if token.startswith("'") and token.endswith("'"):
        return token[1:-1].replace("''", "'")
    try:
        return int(token)
    except ValueError:
        try:
            return float(token)
        except ValueError:
            return token


def _resolve(expr, row, params, position):
    expr = expr.strip()
    if expr == "?":
        value = params[position[0]]
        position[0] += 1
        return value
    if expr.upper() == "NULL":
        return None
    match = re.fullmatch(r"(?i)datetime\((.+)\)", expr)
    if match:
        inner = match.group(1)
        parts = _split_csv(inner)
        value = _resolve(parts[0], row, params, position)
        if isinstance(value, str) and "T" in value:
            value = value.replace("T", " ")
        if value == "now":
            value = _now()
        if len(parts) > 1:
            modifier = _resolve(parts[1], row, params, position)
            if modifier == "unixepoch":
                return datetime.fromtimestamp(float(value), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            if modifier.startswith("-") or modifier.startswith("+"):
                amount = int(re.findall(r"-?\d+", modifier)[0])
                unit = "minutes" if "minute" in modifier else "hours" if "hour" in modifier else "days"
                value = _parse_datetime(value) + timedelta(**{unit: amount})
                return value.strftime("%Y-%m-%d %H:%M:%S")
        if value == "now":
            return _now().strftime("%Y-%m-%d %H:%M:%S")
        return str(value)
    match = re.fullmatch(r"(?i)date\((.+)\)", expr)
    if match:
        value = _resolve(match.group(1), row, params, position)
        if value == "now":
            return _now().strftime("%Y-%m-%d")
        return str(value)[:10]
    match = re.fullmatch(r"(?i)lower\((.+)\)", expr)
    if match:
        value = _resolve(match.group(1), row, params, position)
        return str(value).lower() if value is not None else None
    match = re.fullmatch(r"(?i)coalesce\((.+)\)", expr)
    if match:
        for part in _split_csv(match.group(1)):
            value = _resolve(part, row, params, position)
            if value is not None:
                return value
        return None
    if " || " in expr:
        return "".join(str(_resolve(part, row, params, position)) for part in expr.split(" || "))
    match = re.fullmatch(r"(.+?)\s*[+-]\s*(\d+)", expr)
    if match:
        base = _resolve(match.group(1), row, params, position)
        return base + (1 if expr.strip().split()[-2] == "+" else -1) * int(match.group(2))
    if expr in row:
        return row[expr]
    if "." in expr:
        alias, field = expr.split(".", 1)
        if alias in row and isinstance(row[alias], dict):
            return row[alias].get(field)
    if expr.startswith("'") and expr.endswith("'"):
        return expr[1:-1].replace("''", "'")
    try:
        return int(expr)
    except ValueError:
        try:
            return float(expr)
        except ValueError:
            return expr


def _split_csv(text):
    parts, start, depth = [], 0, 0
    quote = False
    for i, char in enumerate(text):
        if char == "'":
            quote = not quote
        elif not quote:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "," and depth == 0:
                parts.append(text[start:i].strip())
                start = i + 1
    parts.append(text[start:].strip())
    return parts


def _split_logic(text):
    parts, start, depth, quote = [], 0, 0, False
    i = 0
    while i < len(text):
        char = text[i]
        if char == "'":
            quote = not quote
        elif not quote:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif depth == 0 and text[i:i + 4].upper() == " AND":
                parts.append((text[start:i].strip(), "AND"))
                i += 4
                start = i
                continue
            elif depth == 0 and text[i:i + 3].upper() == " OR":
                parts.append((text[start:i].strip(), "OR"))
                i += 3
                start = i
                continue
        i += 1
    parts.append((text[start:].strip(), None))
    return parts


def _evaluate_condition(condition, row, params, position):
    condition = condition.strip()
    if condition.startswith("(") and condition.endswith(")"):
        return _evaluate_where(condition[1:-1], row, params, position)
    match = re.match(r"(?i)^(.+?)\s+(NOT\s+)?IN\s*\((.*)\)$", condition)
    if match:
        left = _resolve(match.group(1), row, params, position)
        values = [_resolve(v, row, params, position) for v in _split_csv(match.group(3))]
        return (left not in values) if match.group(2) else (left in values)
    match = re.match(r"(?i)^(.+?)\s+IS\s+(NOT\s+)?NULL$", condition)
    if match:
        value = _resolve(match.group(1), row, params, position)
        return value is not None if match.group(2) else value is None
    match = re.match(r"(?i)^(.+?)\s*(>=|<=|<>|!=|=|>|<)\s*(.+)$", condition)
    if match:
        left = _resolve(match.group(1), row, params, position)
        right = _resolve(match.group(3), row, params, position)
        op = match.group(2)
        if op == "=":
            return left == right
        if op in ("<>", "!="):
            return left != right
        if op == ">":
            return left > right
        if op == "<":
            return left < right
        if op == ">=":
            return left >= right
        if op == "<=":
            return left <= right
    match = re.match(r"(?i)^(.+?)\s+LIKE\s+(.+)$", condition)
    if match:
        left = str(_resolve(match.group(1), row, params, position))
        right = str(_resolve(match.group(2), row, params, position)).replace("%", ".*")
        return re.fullmatch(right, left, re.I) is not None
    return True


def _evaluate_where(text, row, params, position):
    parts = _split_logic(text)
    result = _evaluate_condition(parts[0][0], row, params, position)
    for index in range(1, len(parts)):
        condition = parts[index][0]
        op = parts[index - 1][1]
        current = _evaluate_condition(condition, row, params, position)
        result = (result and current) if op == "AND" else (result or current)
    return result


def _join_rows(base, joins, db, base_alias):
    output = []
    for doc in base:
        row = dict(doc)
        row[base_alias] = doc
        row["_base"] = doc
        for table, alias, on in joins:
            join_docs = list(db[_table(table)].find())
            match = re.match(r"(.+?)\s*=\s*(.+)", on)
            if not match:
                continue
            left, right = match.group(1).strip(), match.group(2).strip()
            for join_doc in join_docs:
                candidate = dict(row)
                candidate[alias] = join_doc
                if _resolve(left, candidate, [], [0]) == _resolve(right, candidate, [], [0]):
                    row = candidate
                    break
        output.append(row)
    return output


class MongoDatabase:
    def __init__(self, uri, db_name):
        if uri == "mongomock://":
            global _MONGO_MOCK_CLIENT
            import mongomock
            if _MONGO_MOCK_CLIENT is None:
                _MONGO_MOCK_CLIENT = mongomock.MongoClient()
            self.client = _MONGO_MOCK_CLIENT
        else:
            self.client = MongoClient(uri, serverSelectionTimeoutMS=10000)
        self.db = self.client[db_name]

    def __getitem__(self, name):
        return self.db[_table(name)]

    def execute(self, sql, params=()):
        sql = re.sub(r"\s+", " ", sql).strip()
        params = tuple(params or ())
        upper = sql.upper()
        if upper.startswith(("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")):
            return Cursor()
        if upper.startswith("INSERT"):
            return self._insert(sql, params)
        if upper.startswith("UPDATE"):
            return self._update(sql, params)
        if upper.startswith("DELETE"):
            return self._delete(sql, params)
        if upper.startswith("SELECT"):
            return self._select(sql, params)
        return Cursor()

    def executemany(self, sql, rows):
        cursor = Cursor()
        for row in rows:
            cursor = self.execute(sql, row)
        return cursor

    def _insert(self, sql, params):
        ignore = bool(re.match(r"(?i)^INSERT\s+OR\s+IGNORE", sql))
        match = re.match(r"(?i)^INSERT(?:\s+OR\s+IGNORE)?\s+INTO\s+(\w+)\s*\((.*?)\)\s+VALUES\s*\((.*?)\)", sql)
        if not match:
            return Cursor()
        table, columns, values = match.groups()
        fields = [x.strip() for x in columns.split(",")]
        parts = _split_csv(values)
        position = [0]
        doc = {}
        for field, part in zip(fields, parts):
            doc[field] = _resolve(part, {}, params, position)
        for field, value in _defaults(table).items():
            doc.setdefault(field, value)
        if "id" not in doc:
            doc["id"] = self._next_id(table)
        try:
            self.db[_table(table)].insert_one(doc)
        except DuplicateKeyError as exc:
            if ignore:
                return Cursor(rowcount=0)
            raise IntegrityError(str(exc)) from exc
        return Cursor(lastrowid=doc["id"], rowcount=1)

    def _next_id(self, table):
        result = self.db.hall_counters.find_one_and_update(
            {"key": table}, {"$inc": {"sequence": 1}}, upsert=True, return_document=True
        )
        return result["sequence"]

    def _update(self, sql, params):
        match = re.match(r"(?i)^UPDATE\s+(\w+)\s+SET\s+(.+?)(?:\s+WHERE\s+(.+))?$", sql)
        if not match:
            return Cursor()
        table, set_sql, where = match.groups()
        docs = list(self.db[_table(table)].find())
        changed = 0
        for doc in docs:
            row = Row(doc)
            position = [set_sql.count("?")]
            if where and not _evaluate_where(where, row, params, position):
                continue
            position = [0]
            for assignment in _split_csv(set_sql):
                field, value = assignment.split("=", 1)
                field = field.strip()
                value = value.strip()
                if re.fullmatch(r"(?i)\w+\+\d+", value):
                    doc[field] = doc.get(field, 0) + int(value.split("+", 1)[1])
                elif re.fullmatch(r"(?i)\w+-\d+", value):
                    doc[field] = doc.get(field, 0) - int(value.split("-", 1)[1])
                else:
                    doc[field] = _resolve(value, row, params, position)
            self.db[_table(table)].replace_one({"_id": doc["_id"]}, doc)
            changed += 1
        return Cursor(rowcount=changed)

    def _delete(self, sql, params):
        match = re.match(r"(?i)^DELETE\s+FROM\s+(\w+)(?:\s+WHERE\s+(.+))?$", sql)
        if not match:
            return Cursor()
        table, where = match.groups()
        docs = list(self.db[_table(table)].find())
        ids = []
        for doc in docs:
            position = [0]
            if not where or _evaluate_where(where, Row(doc), params, position):
                ids.append(doc["_id"])
        result = self.db[_table(table)].delete_many({"_id": {"$in": ids}})
        return Cursor(rowcount=result.deleted_count)

    def _select(self, sql, params):
        if " FROM " not in sql.upper():
            fields = sql[6:].strip()
            return Cursor([self._project(fields, [{}], {}, params)])
        if "FROM bookings b" in sql and "datetime(b.booking_date" in sql:
            hall_id, date, *rest = params
            status_count = len(params) - (7 if "AND b.id != ?" in sql else 6)
            statuses = rest[:status_count]
            requested_end = rest[status_count + 1]
            requested_start = rest[status_count + 3]
            exclude_id = rest[status_count + 4] if len(rest) > status_count + 4 else None
            hall = self.db[_table("halls")].find_one({"id": hall_id})
            buffer = hall.get("buffer_minutes", 0) if hall else 0
            selected = []
            for doc in self.db[_table("bookings")].find():
                if doc.get("hall_id") != hall_id or doc.get("booking_date") != date:
                    continue
                if doc.get("status") not in statuses or doc.get("id") == exclude_id:
                    continue
                start_m = int(doc["start_time"][:2]) * 60 + int(doc["start_time"][3:])
                end_m = int(doc["end_time"][:2]) * 60 + int(doc["end_time"][3:])
                requested_end_m = int(requested_end[:2]) * 60 + int(requested_end[3:])
                requested_start_m = int(requested_start[:2]) * 60 + int(requested_start[3:])
                if (
                    start_m < requested_end_m + buffer
                    and end_m + buffer > requested_start_m
                ):
                    selected.append({
                        "id": doc["id"], "title": doc["title"],
                        "start_time": doc["start_time"], "end_time": doc["end_time"],
                        "status": doc["status"],
                    })
            return Cursor(selected)
        match = re.match(
            r"(?i)^SELECT\s+(.*?)\s+FROM\s+(\w+)(?:\s+(?!WHERE\b|GROUP\b|ORDER\b|LIMIT\b)(\w+))?(.*)$", sql
        )
        if not match:
            return Cursor()
        fields, table, alias, rest = match.groups()
        alias = alias or table
        joins = []
        where = ""
        group = ""
        order = ""
        limit = None
        offset = 0
        join_match = re.findall(r"(?i)JOIN\s+(\w+)(?:\s+(\w+))?\s+ON\s+(.+?)(?=\s+JOIN|\s+WHERE|\s+GROUP|\s+ORDER|\s+LIMIT|$)", rest)
        for jt, ja, on in join_match:
            joins.append((jt, ja or jt, on))
        for keyword in ("WHERE", "GROUP BY", "ORDER BY", "LIMIT"):
            pass
        where_match = re.search(r"(?i)\sWHERE\s+(.+?)(?=\sGROUP\s+BY|\sORDER\s+BY|\sLIMIT|$)", rest)
        group_match = re.search(r"(?i)\sGROUP\s+BY\s+(.+?)(?=\sORDER\s+BY|\sLIMIT|$)", rest)
        order_match = re.search(r"(?i)\sORDER\s+BY\s+(.+?)(?=\sLIMIT|$)", rest)
        limit_match = re.search(r"(?i)\sLIMIT\s+(\?|[\d]+)", rest)
        offset_match = re.search(r"(?i)\sOFFSET\s+(\?|[\d]+)", rest)
        if where_match:
            where = where_match.group(1)
        if group_match:
            group = group_match.group(1)
        if order_match:
            order = order_match.group(1)
        if limit_match:
            if limit_match.group(1) == "?":
                limit = params[-2] if offset_match else params[-1]
            else:
                limit = int(limit_match.group(1))
        if offset_match:
            offset = params[-1] if offset_match.group(1) == "?" else int(offset_match.group(1))

        base = list(self.db[_table(table)].find())
        rows = _join_rows(base, joins, self.db, alias)
        if where:
            rows = [
                r for r in rows
                if _evaluate_where(where, r, params, [0])
            ]
        if re.match(r"(?i)^COUNT\(\*\)", fields) and not rows:
            return Cursor([{"COUNT(*)": 0}])
        if group:
            grouped = {}
            for row in rows:
                key = _resolve(group, row, params, [0])
                grouped.setdefault(key, []).append(row)
            rows = list(grouped.values())
        else:
            rows = [[r] for r in rows]
        selected = []
        for group_rows in rows:
            row = group_rows[0]
            selected.append(self._project(fields, group_rows, row, params))
        if order:
            for item in reversed(order.split(",")):
                item = item.strip()
                desc = item.upper().endswith(" DESC")
                key = item.rsplit(" ", 1)[0] if desc else item
                selected.sort(
                    key=lambda r: r.get(key.split(".")[-1], ""),
                    reverse=desc,
                )
        if limit is not None:
            selected = selected[offset:offset + limit]
        return Cursor(selected)

    def _project(self, fields, group_rows, row, params):
        if fields.strip() == "1":
            return {"1": 1}
        if re.match(r"(?i)^COUNT\(\*\)", fields):
            return {fields.split()[0]: len(group_rows)}
        if re.match(r"(?i)^COALESCE\(SUM\(", fields):
            field = re.search(r"SUM\((.+?)\)", fields).group(1)
            values = [_resolve(field, r, params, [0]) for r in group_rows]
            return {fields: sum(v or 0 for v in values)}
        out = {}
        for item in _split_csv(fields):
            if re.match(r"(?i)^COUNT\(\*\)\s+\w+$", item):
                out[item.split()[-1]] = len(group_rows)
                continue
            match = re.match(r"(?i)^(.+?)\s+AS\s+(\w+)$", item)
            field = match.group(1) if match else item
            name = match.group(2) if match else field.split(".")[-1]
            if field.endswith(".*"):
                prefix = field[:-2]
                source = row.get(prefix, row)
                out.update({k: v for k, v in source.items() if k != "_id"})
            elif field == "*":
                out.update({k: v for k, v in row["_base"].items() if k != "_id"})
            else:
                out[name] = _resolve(field, row, params, [0])
        return out

    def ensure_indexes(self):
        indexes = {
            "hall_users": [([("email", 1)], True), ([("corex_user_id", 1)], True)],
            "hall_blocks": [([("name", 1)], True)],
            "hall_halls": [([("block_id", 1), ("name", 1)], True)],
            "hall_booking_requests": [([("hall_id", 1), ("booking_date", 1), ("start_time", 1)], False)],
            "hall_notifications": [([("user_id", 1), ("is_read", 1), ("id", -1)], False)],
            "hall_sso_nonces": [([("nonce", 1)], True)],
            "hall_password_reset_tokens": [([("token_hash", 1)], True)],
            "hall_notification_events": [([("user_id", 1), ("booking_id", 1), ("kind", 1)], True)],
            "hall_blocked_slots": [([("hall_id", 1), ("start_at", 1), ("end_at", 1)], False)],
            "hall_waitlist": [([("hall_id", 1), ("booking_date", 1), ("start_time", 1)], False)],
            "hall_seat_reservations": [([("hall_id", 1), ("booking_date", 1), ("session_key", 1)], False)],
            "hall_seat_assignments": [([("hall_id", 1), ("booking_date", 1), ("session_key", 1), ("seat_number", 1)], True)],
            "hall_counters": [([("key", 1)], True)],
        }
        for collection_name, specs in indexes.items():
            collection = self.db[collection_name]
            for spec in specs:
                keys, unique = spec
                sparse = collection_name == "hall_users" and keys == [("corex_user_id", 1)]
                collection.create_index(keys, unique=unique, sparse=sparse)

    def close(self):
        pass


def _connect(uri, db_name):
    return MongoDatabase(uri, db_name)


def get_db():
    if "db" not in g:
        g.db = _connect(
            current_app.config["MONGO_URI"],
            current_app.config["MONGO_DB_NAME"],
        )
    return g.db


def close_db(_exc=None):
    g.pop("db", None)


@contextmanager
def transaction(db):
    yield db


def init_db(app):
    from .seed import seed_defaults

    db = _connect(app.config["MONGO_URI"], app.config["MONGO_DB_NAME"])
    db.ensure_indexes()
    seed_defaults(db, app.config)

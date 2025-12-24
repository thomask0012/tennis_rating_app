import sqlite3
from datetime import datetime, timedelta, timezone, date
import pandas as pd
import streamlit as st
import os
import shutil

DB_PATH = "tennis_elo_web_test.db"
UTC = timezone.utc
ADMIN_HANDLE = "admin1204"


# ----------------------------
# Utility
# ----------------------------
def now_utc_iso():
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def parse_iso(dt_str: str) -> datetime:
    return datetime.fromisoformat(dt_str)


def pair_key(a: int, b: int) -> str:
    lo, hi = (a, b) if a < b else (b, a)
    return f"{lo}-{hi}"


def ym_from_date(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


# ----------------------------
# DB helpers / migration
# ----------------------------
def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def table_exists(conn, table: str) -> bool:
    cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?;", (table,))
    return cur.fetchone() is not None


def get_columns(conn, table: str) -> set[str]:
    cur = conn.execute(f"PRAGMA table_info({table});")
    return {r[1] for r in cur.fetchall()}


def set_if_missing(conn, key, value):
    cur = conn.execute("SELECT value FROM system WHERE key=?;", (key,))
    if cur.fetchone() is None:
        conn.execute("INSERT INTO system(key, value) VALUES(?, ?);", (key, value))


def get_setting(conn, key, cast=str):
    cur = conn.execute("SELECT value FROM system WHERE key=?;", (key,))
    row = cur.fetchone()
    if not row:
        return None
    return cast(row[0])


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO system(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value;",
        (key, str(value))
    )
    conn.commit()


def init_db(conn):
    # Base tables
    conn.execute("""
    CREATE TABLE IF NOT EXISTS players (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        seed_rank INTEGER,
        elo REAL NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    );
    """)

    conn.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        handle TEXT UNIQUE NOT NULL,
        real_name TEXT NOT NULL,
        player_id INTEGER,
        role TEXT NOT NULL DEFAULT 'user',
        created_at TEXT NOT NULL
    );
    """)

    conn.execute("""
    CREATE TABLE IF NOT EXISTS matches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        played_at TEXT NOT NULL,              -- 'YYYY-MM-DD'
        p1_id INTEGER NOT NULL,
        p2_id INTEGER NOT NULL,
        winner_id INTEGER NOT NULL,
        score TEXT,
        note TEXT,
        status TEXT NOT NULL DEFAULT 'active', -- active/void
        created_by_handle TEXT NOT NULL,
        created_at TEXT NOT NULL,             -- ISO UTC
        voided_at TEXT,
        voided_by_handle TEXT
    );
    """)

    conn.execute("""
    CREATE TABLE IF NOT EXISTS match_keys (
        match_id INTEGER PRIMARY KEY,
        played_at TEXT NOT NULL,
        pair_key TEXT NOT NULL,
        winner_id INTEGER NOT NULL,
        UNIQUE(played_at, pair_key, winner_id)
    );
    """)

    # Monthly Elo table (this month only)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS monthly_ratings (
        month TEXT NOT NULL,                 -- 'YYYY-MM'
        player_id INTEGER NOT NULL,
        elo REAL NOT NULL,
        played INTEGER NOT NULL DEFAULT 0,   -- 1 if played >=1 match in that month
        updated_at TEXT NOT NULL,
        PRIMARY KEY (month, player_id)
    );
    """)

    conn.execute("""
    CREATE TABLE IF NOT EXISTS system (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """)

    # Defaults
    set_if_missing(conn, "mean_elo", "1000")
    set_if_missing(conn, "k_factor", "32")

    # legacy (optional) - kept if you used before
    set_if_missing(conn, "alpha_monthly", "0.98")
    set_if_missing(conn, "last_regression_ym", "")

    # Combined ranking weights (ATP-like recency emphasis)
    # cumulative_weight decays each month: cumulative_weight *= cumulative_decay
    set_if_missing(conn, "cumulative_weight", "1.0")
    set_if_missing(conn, "cumulative_decay", "0.75")
    set_if_missing(conn, "last_weight_update_ym", "")

    conn.commit()

    # ---- Migration for old DBs ----
    if table_exists(conn, "users"):
        cols = get_columns(conn, "users")
        if "real_name" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN real_name TEXT;")
        if "player_id" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN player_id INTEGER;")
        if "role" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'user';")
        if "created_at" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN created_at TEXT;")
        conn.commit()

    if table_exists(conn, "matches"):
        cols = get_columns(conn, "matches")
        needed = [
            ("score", "TEXT"),
            ("note", "TEXT"),
            ("status", "TEXT"),
            ("created_by_handle", "TEXT"),
            ("created_at", "TEXT"),
            ("voided_at", "TEXT"),
            ("voided_by_handle", "TEXT"),
        ]
        for col, typ in needed:
            if col not in cols:
                if col == "status":
                    conn.execute("ALTER TABLE matches ADD COLUMN status TEXT DEFAULT 'active';")
                else:
                    conn.execute(f"ALTER TABLE matches ADD COLUMN {col} {typ};")
        conn.commit()


def ensure_admin1204(conn):
    """admin1204는 항상 존재 + 항상 admin. (player_id=None 관리 전용)"""
    cur = conn.execute("SELECT handle FROM users WHERE handle=?;", (ADMIN_HANDLE,))
    row = cur.fetchone()
    if not row:
        conn.execute("""
            INSERT INTO users(handle, real_name, player_id, role, created_at)
            VALUES(?, 'ADMIN', NULL, 'admin', ?);
        """, (ADMIN_HANDLE, now_utc_iso()))
        conn.commit()
    else:
        conn.execute("UPDATE users SET role='admin' WHERE handle=?;", (ADMIN_HANDLE,))
        conn.commit()


# ----------------------------
# Auth / User
# ----------------------------
def get_user(conn, handle: str):
    if not handle:
        return None
    cur = conn.execute("SELECT handle, real_name, player_id, role FROM users WHERE handle=?;", (handle,))
    row = cur.fetchone()
    if not row:
        return None
    return {"handle": row[0], "real_name": row[1], "player_id": row[2], "role": row[3]}


def register_user(conn, handle: str, real_name: str):
    handle = handle.strip()
    real_name = real_name.strip()

    if not handle or not real_name:
        return False, "아이디/실명은 비어 있을 수 없습니다."

    if handle == ADMIN_HANDLE:
        return False, "admin1204는 시스템 관리자 계정입니다. 로그인으로 들어가세요."

    cur = conn.execute("SELECT 1 FROM users WHERE handle=?;", (handle,))
    if cur.fetchone():
        return False, "이미 존재하는 아이디입니다. 로그인으로 들어가세요."

    cur = conn.execute("SELECT id FROM players WHERE name=? AND active=1;", (real_name,))
    row = cur.fetchone()
    if not row:
        return False, "해당 실명이 선수 명단에 없습니다. 관리자에게 선수 추가를 요청하세요."

    player_id = int(row[0])

    cur = conn.execute("SELECT handle FROM users WHERE player_id=?;", (player_id,))
    taken = cur.fetchone()
    if taken:
        return False, f"이 선수({real_name})는 이미 다른 아이디({taken[0]})에 연결되어 있습니다."

    conn.execute("""
        INSERT INTO users(handle, real_name, player_id, role, created_at)
        VALUES(?, ?, ?, 'user', ?);
    """, (handle, real_name, player_id, now_utc_iso()))
    conn.commit()
    return True, f"등록 완료! ({real_name} / {handle})"


def login_user(conn, handle: str):
    handle = handle.strip()
    if not handle:
        return False, None, "아이디가 비어있습니다."
    user = get_user(conn, handle)
    if not user:
        return False, None, "아이디가 없습니다. 먼저 등록하세요."
    return True, user, "로그인 성공"


def get_users_df(conn) -> pd.DataFrame:
    return pd.read_sql_query("""
        SELECT id, handle, real_name, player_id, role, created_at
        FROM users
        ORDER BY created_at ASC;
    """, conn)


# ----------------------------
# Players
# ----------------------------
def get_players_df(conn) -> pd.DataFrame:
    return pd.read_sql_query("""
        SELECT id, name, seed_rank, ROUND(elo, 1) AS elo, active, created_at
        FROM players
        ORDER BY active DESC, elo DESC, seed_rank ASC, name ASC;
    """, conn)


def add_player(conn, name: str, seed_rank: int | None):
    name = name.strip()
    if not name:
        return False, "이름이 비어있습니다."

    mean_elo = float(get_setting(conn, "mean_elo", float))
    created = now_utc_iso()

    # 신규 선수는 평균 Elo (seed는 초기 16명만 참고용)
    elo0 = mean_elo if seed_rank is None else (1200.0 - 20.0 * (seed_rank - 1))

    try:
        conn.execute("""
            INSERT INTO players(name, seed_rank, elo, active, created_at)
            VALUES(?, ?, ?, 1, ?);
        """, (name, seed_rank, elo0, created))
        conn.commit()
        return True, f"추가됨: {name} (Elo={elo0:.0f})"
    except sqlite3.IntegrityError:
        return False, "이미 존재하는 이름입니다."


def set_player_active(conn, player_id: int, active: bool):
    conn.execute("UPDATE players SET active=? WHERE id=?;", (1 if active else 0, player_id))
    conn.commit()


# ----------------------------
# Elo core
# ----------------------------
def expected_score(r_a, r_b):
    return 1.0 / (1.0 + 10 ** ((r_b - r_a) / 400))


def elo_update(r_w, r_l, k=32.0):
    e_w = expected_score(r_w, r_l)
    e_l = expected_score(r_l, r_w)
    return (r_w + k * (1 - e_w), r_l + k * (0 - e_l))


def recompute_all_ratings(conn):
    """누적 Elo: 모든 active 경기 기록 반영"""
    k = float(get_setting(conn, "k_factor", float))
    mean_elo = float(get_setting(conn, "mean_elo", float))

    # reset to initial
    cur = conn.execute("SELECT id, seed_rank FROM players;")
    for pid, r in cur.fetchall():
        base = mean_elo if r is None else (1200.0 - 20.0 * (int(r) - 1))
        conn.execute("UPDATE players SET elo=? WHERE id=?;", (base, pid))
    conn.commit()

    matches = pd.read_sql_query("""
        SELECT id, played_at, p1_id, p2_id, winner_id
        FROM matches
        WHERE status='active'
        ORDER BY played_at ASC, id ASC;
    """, conn)

    cur = conn.execute("SELECT id, elo FROM players;")
    ratings = {pid: float(elo) for pid, elo in cur.fetchall()}

    for _, row in matches.iterrows():
        p1 = int(row["p1_id"])
        p2 = int(row["p2_id"])
        w = int(row["winner_id"])
        l = p2 if w == p1 else p1
        if w not in ratings or l not in ratings:
            continue
        r_w_new, r_l_new = elo_update(ratings[w], ratings[l], k=k)
        ratings[w] = r_w_new
        ratings[l] = r_l_new

    for pid, elo in ratings.items():
        conn.execute("UPDATE players SET elo=? WHERE id=?;", (elo, pid))
    conn.commit()


def ensure_month_initialized(conn, today: date) -> str:
    """이번 달 monthly_ratings가 active 선수 전원에 대해 존재하도록 보장"""
    month = ym_from_date(today)
    mean_elo = float(get_setting(conn, "mean_elo", float))

    player_ids = [r[0] for r in conn.execute("SELECT id FROM players WHERE active=1;").fetchall()]
    for pid in player_ids:
        conn.execute("""
            INSERT INTO monthly_ratings(month, player_id, elo, played, updated_at)
            VALUES(?, ?, ?, 0, ?)
            ON CONFLICT(month, player_id) DO NOTHING;
        """, (month, pid, mean_elo, now_utc_iso()))
    conn.commit()
    return month


def recompute_monthly_ratings(conn, month: str):
    """월간 Elo: 해당 월 경기만 반영 (월초 리셋 = mean_elo, played=0)"""
    k = float(get_setting(conn, "k_factor", float))
    mean_elo = float(get_setting(conn, "mean_elo", float))

    pids = [r[0] for r in conn.execute("SELECT id FROM players WHERE active=1;").fetchall()]
    for pid in pids:
        conn.execute("""
            INSERT INTO monthly_ratings(month, player_id, elo, played, updated_at)
            VALUES(?, ?, ?, 0, ?)
            ON CONFLICT(month, player_id) DO UPDATE SET
              elo=excluded.elo, played=0, updated_at=excluded.updated_at;
        """, (month, pid, mean_elo, now_utc_iso()))
    conn.commit()

    m = pd.read_sql_query("""
        SELECT id, played_at, p1_id, p2_id, winner_id
        FROM matches
        WHERE status='active'
          AND substr(played_at,1,7)=?
        ORDER BY played_at ASC, id ASC;
    """, conn, params=(month,))

    ratings = {pid: mean_elo for pid in pids}
    played_flag = {pid: 0 for pid in pids}

    for _, row in m.iterrows():
        p1 = int(row["p1_id"]); p2 = int(row["p2_id"])
        w = int(row["winner_id"]); l = p2 if w == p1 else p1
        if p1 not in ratings or p2 not in ratings:
            continue

        r_w_new, r_l_new = elo_update(ratings[w], ratings[l], k=k)
        ratings[w] = r_w_new
        ratings[l] = r_l_new
        played_flag[p1] = 1
        played_flag[p2] = 1

    for pid in pids:
        conn.execute("""
            UPDATE monthly_ratings
            SET elo=?, played=?, updated_at=?
            WHERE month=? AND player_id=?;
        """, (ratings[pid], played_flag[pid], now_utc_iso(), month, pid))
    conn.commit()


def monthly_weight_tick(conn, today: date) -> tuple[bool, str]:
    """
    매달 1회(해당 월 최초 실행 시):
      cumulative_weight *= cumulative_decay
    """
    current_ym = ym_from_date(today)
    last = (get_setting(conn, "last_weight_update_ym", str) or "").strip()
    if last == current_ym:
        return False, f"이번 달({current_ym}) 누적 가중치 갱신은 이미 적용됨"

    w = float(get_setting(conn, "cumulative_weight", float))
    decay = float(get_setting(conn, "cumulative_decay", float))
    new_w = w * decay

    set_setting(conn, "cumulative_weight", new_w)
    set_setting(conn, "last_weight_update_ym", current_ym)
    return True, f"누적 가중치 갱신: {w:.4f} → {new_w:.4f} (decay={decay:.3f})"


# ----------------------------
# Matches + Permissions
# ----------------------------
def get_matches_df(conn) -> pd.DataFrame:
    return pd.read_sql_query("""
        SELECT m.id, m.played_at,
               p1.name AS p1, p2.name AS p2, w.name AS winner,
               m.score, m.note,
               m.status, m.created_by_handle, m.created_at,
               m.voided_at, m.voided_by_handle,
               m.p1_id, m.p2_id, m.winner_id
        FROM matches m
        JOIN players p1 ON m.p1_id=p1.id
        JOIN players p2 ON m.p2_id=p2.id
        JOIN players w  ON m.winner_id=w.id
        ORDER BY m.created_at DESC, m.id DESC;
    """, conn)


def can_edit_24h(created_at_iso: str, actor_role: str, actor_handle: str, created_by: str) -> tuple[bool, str]:
    if actor_role == "admin":
        return True, "admin"
    if actor_handle != created_by:
        return False, "작성자가 아닙니다."
    created_at = parse_iso(created_at_iso)
    if datetime.now(tz=UTC) - created_at <= timedelta(hours=24):
        return True, "작성자(24시간 이내)"
    return False, "24시간이 지나 작성자는 불가(관리자만)"


def actor_is_in_match(conn, actor_handle: str, p1_id: int, p2_id: int) -> bool:
    user = get_user(conn, actor_handle)
    if not user or user.get("player_id") is None:
        return False
    my_pid = int(user["player_id"])
    return my_pid in (p1_id, p2_id)


def record_match(conn, actor_handle: str, played_at: str, opp_id: int, winner_is_me: bool,
                 score: str, note: str):
    user = get_user(conn, actor_handle)
    if not user or user.get("player_id") is None:
        return False, "이 계정은 선수와 연결되어 있지 않습니다. (등록 필요)"
    my_pid = int(user["player_id"])

    if my_pid == opp_id:
        return False, "본인과 본인의 경기는 등록할 수 없습니다."

    cur = conn.execute("SELECT id, active FROM players WHERE id IN (?, ?);", (my_pid, opp_id))
    rows = cur.fetchall()
    if len(rows) != 2 or any(r[1] == 0 for r in rows):
        return False, "비활성 선수가 포함되어 있어 경기 입력이 불가합니다."

    p1_id = my_pid
    p2_id = opp_id
    winner_id = my_pid if winner_is_me else opp_id
    pk = pair_key(p1_id, p2_id)

    try:
        conn.execute("BEGIN;")
        conn.execute("""
            INSERT INTO matches(played_at, p1_id, p2_id, winner_id, score, note, status, created_by_handle, created_at)
            VALUES(?, ?, ?, ?, ?, ?, 'active', ?, ?);
        """, (played_at, p1_id, p2_id, winner_id, score, note, actor_handle, now_utc_iso()))
        match_id = conn.execute("SELECT last_insert_rowid();").fetchone()[0]

        conn.execute("""
            INSERT INTO match_keys(match_id, played_at, pair_key, winner_id)
            VALUES(?, ?, ?, ?);
        """, (match_id, played_at, pk, winner_id))

        conn.commit()
        return True, f"경기 저장 완료! (match id={match_id})"
    except sqlite3.IntegrityError:
        conn.execute("ROLLBACK;")
        return False, "중복 경기로 판단되어 저장이 차단되었습니다. (같은 날짜+같은 두 선수+같은 승자)"
    except Exception as e:
        conn.execute("ROLLBACK;")
        return False, f"저장 실패: {e}"


def void_or_restore_match(conn, match_id: int, actor_handle: str, make_void: bool):
    actor = get_user(conn, actor_handle)
    if not actor:
        return False, "로그인 정보가 없습니다."
    actor_role = actor["role"]

    cur = conn.execute("SELECT status, created_by_handle, created_at, p1_id, p2_id FROM matches WHERE id=?;", (match_id,))
    row = cur.fetchone()
    if not row:
        return False, "존재하지 않는 match id 입니다."
    status, created_by, created_at_iso, p1_id, p2_id = row

    if actor_role != "admin":
        if actor_handle != created_by:
            return False, "작성자가 아니어서 불가"
        if not actor_is_in_match(conn, actor_handle, int(p1_id), int(p2_id)):
            return False, "본인 경기가 아니어서 불가"

    ok, reason = can_edit_24h(created_at_iso, actor_role, actor_handle, created_by)
    if not ok:
        return False, reason

    if make_void and status == "void":
        return False, "이미 무효 처리된 경기입니다."
    if (not make_void) and status == "active":
        return False, "이미 active 상태입니다."

    if make_void:
        conn.execute("""
            UPDATE matches
            SET status='void', voided_at=?, voided_by_handle=?
            WHERE id=?;
        """, (now_utc_iso(), actor_handle, match_id))
    else:
        conn.execute("""
            UPDATE matches
            SET status='active', voided_at=NULL, voided_by_handle=NULL
            WHERE id=?;
        """, (match_id,))
    conn.commit()
    return True, f"{'무효' if make_void else '복구'} 처리 완료 ({reason})"


def update_match(conn, match_id: int, actor_handle: str,
                 new_played_at: str, new_opp_id: int, winner_is_me: bool,
                 new_score: str, new_note: str):
    actor = get_user(conn, actor_handle)
    if not actor:
        return False, "로그인 정보가 없습니다."
    actor_role = actor["role"]

    cur = conn.execute("""
        SELECT played_at, p1_id, p2_id, winner_id, score, note, status, created_by_handle, created_at
        FROM matches WHERE id=?;
    """, (match_id,))
    row = cur.fetchone()
    if not row:
        return False, "존재하지 않는 match id 입니다."

    _, p1_id, p2_id, winner_id, score, note, status, created_by, created_at_iso = row
    p1_id = int(p1_id); p2_id = int(p2_id); winner_id = int(winner_id)

    if status != "active":
        return False, "무효 처리된 경기는 수정할 수 없습니다. (복구 후 수정)"

    if actor_role != "admin":
        if actor.get("player_id") is None:
            return False, "계정이 선수와 연결되어 있지 않습니다."
        my_pid = int(actor["player_id"])
        if actor_handle != created_by:
            return False, "작성자가 아니어서 수정 불가"
        if my_pid not in (p1_id, p2_id):
            return False, "본인 경기가 아니어서 수정 불가"

    ok, reason = can_edit_24h(created_at_iso, actor_role, actor_handle, created_by)
    if not ok:
        return False, reason

    if actor_role != "admin":
        my_pid = int(actor["player_id"])
        new_p1_id = my_pid
        new_p2_id = int(new_opp_id)
    else:
        new_p1_id = p1_id
        new_p2_id = int(new_opp_id)

    if new_p1_id == new_p2_id:
        return False, "본인과 본인의 경기는 불가합니다."

    cur = conn.execute("SELECT id, active FROM players WHERE id IN (?, ?);", (new_p1_id, new_p2_id))
    rows = cur.fetchall()
    if len(rows) != 2 or any(r[1] == 0 for r in rows):
        return False, "비활성 선수가 포함되어 있어 수정이 불가합니다."

    new_winner_id = new_p1_id if winner_is_me else new_p2_id
    new_pk = pair_key(new_p1_id, new_p2_id)

    try:
        conn.execute("BEGIN;")
        conn.execute("""
            UPDATE matches
            SET played_at=?, p1_id=?, p2_id=?, winner_id=?, score=?, note=?
            WHERE id=?;
        """, (new_played_at, new_p1_id, new_p2_id, new_winner_id, new_score, new_note, match_id))

        conn.execute("DELETE FROM match_keys WHERE match_id=?;", (match_id,))
        conn.execute("""
            INSERT INTO match_keys(match_id, played_at, pair_key, winner_id)
            VALUES(?, ?, ?, ?);
        """, (match_id, new_played_at, new_pk, new_winner_id))

        conn.commit()
        return True, f"수정 완료 ({reason})"
    except sqlite3.IntegrityError:
        conn.execute("ROLLBACK;")
        return False, "중복 경기로 판단되어 수정이 차단되었습니다. (같은 날짜+같은 두 선수+같은 승자)"
    except Exception as e:
        conn.execute("ROLLBACK;")
        return False, f"수정 실패: {e}"


# ----------------------------
# Backup/Restore (Admin only)
# ----------------------------
def admin_backup_restore_ui():
    st.divider()
    st.write("## 💾 데이터 백업 / 복원 (관리자 전용)")
    st.caption("무료 배포 환경에서는 서버가 재시작되며 DB 파일이 초기화될 수 있어요. "
               "주기적으로 DB를 내려받아 보관해두면 안전합니다.")

    if os.path.exists(DB_PATH):
        with open(DB_PATH, "rb") as f:
            st.download_button(
                label="⬇️ DB 백업 다운로드 (.db)",
                data=f,
                file_name=f"tennis_elo_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db",
                mime="application/octet-stream",
            )
    else:
        st.warning("DB 파일이 아직 생성되지 않았습니다.")

    st.write("### ⬆️ DB 복원 업로드")
    uploaded = st.file_uploader("백업받은 .db 파일을 업로드하면 서버 DB를 교체합니다.", type=["db"])
    if uploaded is not None:
        st.warning("⚠️ 업로드 즉시 서버 DB가 교체됩니다. 실수 방지를 위해 아래 체크 후 진행하세요.")
        confirm = st.checkbox("네, DB를 교체(복원)하겠습니다.")
        if confirm and st.button("DB 복원 실행"):
            if os.path.exists(DB_PATH):
                shutil.copyfile(DB_PATH, DB_PATH + ".server_backup")
            with open(DB_PATH, "wb") as out:
                out.write(uploaded.getbuffer())

            conn2 = get_conn()
            init_db(conn2)
            ensure_admin1204(conn2)
            st.success("DB 복원 완료! 새로고침(F5)하면 반영됩니다.")


# ----------------------------
# UI
# ----------------------------
st.set_page_config(page_title="Tennis Elo Ranking (ATP-like)", layout="wide")
st.title("🎾 북경 유학생 테니스 (beta) 랭킹")

conn = get_conn()
init_db(conn)
ensure_admin1204(conn)

# month init + monthly weight tick (once per month)
current_month = ensure_month_initialized(conn, date.today())
_ = monthly_weight_tick(conn, date.today())  # silently apply once/month


# Sidebar: Login/Register
with st.sidebar:
    st.header("🔐 로그인 / 등록")
    mode = st.radio("모드", ["로그인", "등록"], horizontal=True)

    if mode == "등록":
        real_name = st.text_input("실명(선수명과 정확히 일치)", value="")
        handle = st.text_input("아이디(영문/숫자 추천)", value="")
        if st.button("등록"):
            ok, msg = register_user(conn, handle, real_name)
            (st.success if ok else st.error)(msg)
            if ok:
                st.session_state["handle"] = handle.strip()
    else:
        handle = st.text_input("아이디", value=st.session_state.get("handle", ""))
        if st.button("로그인"):
            ok, user, msg = login_user(conn, handle)
            (st.success if ok else st.error)(msg)
            if ok:
                st.session_state["handle"] = user["handle"]

    st.divider()
    st.caption("📌 규칙: 경기 추가/수정/무효/복구는 본인 경기만(작성자 24시간, 이후 admin).")

# role 결정(매번 DB 기준)
actor = st.session_state.get("handle", "").strip()
u = get_user(conn, actor) if actor else None
if actor == ADMIN_HANDLE:
    role = "admin"
elif u:
    role = u.get("role", "user")
else:
    role = "user"
st.session_state["role"] = role

with st.sidebar:
    if actor:
        u = get_user(conn, actor)
        if u and u.get("player_id") is not None:
            pname = conn.execute("SELECT name FROM players WHERE id=?;", (int(u["player_id"]),)).fetchone()[0]
            st.caption(f"현재 사용자: **{actor}** / 권한: **{role}** / 선수: **{pname}**")
        else:
            st.caption(f"현재 사용자: **{actor}** / 권한: **{role}**")

# Tabs
tab_names = ["🏆 랭킹", "➕ 내 경기 추가", "🧾 내 기록(수정/무효/복구)"]
if role == "admin":
    tab_names.append("🛠️ 관리자")
tabs = st.tabs(tab_names)


# ----------------------------
# Tab 1: Ranking (UI improved)
# ----------------------------
with tabs[0]:
    st.subheader("🏆 랭킹")

    mean_elo = float(get_setting(conn, "mean_elo", float))
    cum_w = float(get_setting(conn, "cumulative_weight", float))
    decay = float(get_setting(conn, "cumulative_decay", float))

    # Mode selector
    mode = st.radio(
        "보기",
        ["월간 랭킹(이번 달 참가자만)", "누적 랭킹(전체)", "종합 랭킹(월간 메인 + 누적 감쇠)"],
        horizontal=True
    )

    # Load base data
    players_df = get_players_df(conn)
    matches_df = get_matches_df(conn)

    if players_df.empty:
        st.info("선수가 없습니다. (관리자 로그인 후 관리자 탭에서 추가/시드등록)")
    else:
        # recent matches stats (wins/losses) - overall (active only)
        active_players = players_df[players_df["active"] == 1].copy()

        if not matches_df.empty:
            active_matches = matches_df[matches_df["status"] == "active"].copy()
            w_count = active_matches.groupby("winner").size().to_dict()
            losses = {}
            for _, r in active_matches.iterrows():
                loser = r["p2"] if r["winner"] == r["p1"] else r["p1"]
                losses[loser] = losses.get(loser, 0) + 1

            active_players["W_all"] = active_players["name"].map(lambda n: int(w_count.get(n, 0)))
            active_players["L_all"] = active_players["name"].map(lambda n: int(losses.get(n, 0)))
        else:
            active_players["W_all"] = 0
            active_players["L_all"] = 0

        # Monthly table
        monthly_df = pd.read_sql_query("""
            SELECT p.id AS player_id, p.name, p.active,
                   ROUND(m.elo, 1) AS monthly_elo,
                   m.played
            FROM players p
            LEFT JOIN monthly_ratings m
              ON m.player_id=p.id AND m.month=?
            WHERE p.active=1;
        """, conn, params=(current_month,))

        # Ensure monthly exists (should, but safe)
        if monthly_df["monthly_elo"].isna().any():
            ensure_month_initialized(conn, date.today())
            recompute_monthly_ratings(conn, current_month)
            monthly_df = pd.read_sql_query("""
                SELECT p.id AS player_id, p.name, p.active,
                       ROUND(m.elo, 1) AS monthly_elo,
                       m.played
                FROM players p
                LEFT JOIN monthly_ratings m
                  ON m.player_id=p.id AND m.month=?
                WHERE p.active=1;
            """, conn, params=(current_month,))

        # Combine for display
        base = active_players.merge(monthly_df[["player_id", "name", "monthly_elo", "played"]], on="name", how="left")
        base["monthly_elo"] = base["monthly_elo"].fillna(mean_elo).astype(float)
        base["played"] = base["played"].fillna(0).astype(int)
        base["cumulative_elo"] = base["elo"].astype(float)

        # Final score: monthly is main; cumulative is a decayed "memory" centered around mean to keep scale sane
        # final = monthly + w*(cumulative-mean)
        base["final_score"] = (base["monthly_elo"] + cum_w * (base["cumulative_elo"] - mean_elo)).round(1)

        # Monthly stats (this month wins/losses)
        if not matches_df.empty:
            mm = matches_df[(matches_df["status"] == "active") & (matches_df["played_at"].str.startswith(current_month))].copy()
            mw = mm.groupby("winner").size().to_dict()
            ml = {}
            for _, r in mm.iterrows():
                loser = r["p2"] if r["winner"] == r["p1"] else r["p1"]
                ml[loser] = ml.get(loser, 0) + 1
            base["W_m"] = base["name"].map(lambda n: int(mw.get(n, 0)))
            base["L_m"] = base["name"].map(lambda n: int(ml.get(n, 0)))
        else:
            base["W_m"] = 0
            base["L_m"] = 0

        base["Played_m"] = base["W_m"] + base["L_m"]

        if mode == "월간 랭킹(이번 달 참가자만)":
            view = base[base["played"] == 1].copy()
            view = view.sort_values(["monthly_elo", "W_m"], ascending=[False, False]).reset_index(drop=True)
            view.index = view.index + 1
            st.caption(f"이번 달: {current_month} / 참가자만 표시")
            st.dataframe(
                view[["name", "monthly_elo", "W_m", "L_m", "Played_m"]],
                use_container_width=True
            )

        elif mode == "누적 랭킹(전체)":
            view = base.copy()
            view = view.sort_values(["cumulative_elo", "W_all"], ascending=[False, False]).reset_index(drop=True)
            view.index = view.index + 1
            st.caption("누적 Elo(전체 경기 기반)")
            st.dataframe(
                view[["name", "cumulative_elo", "W_all", "L_all"]],
                use_container_width=True
            )

        else:
            view = base[base["played"] == 1].copy()  # 종합도 월 참가자만 (요청 반영)
            view = view.sort_values(["final_score", "monthly_elo"], ascending=[False, False]).reset_index(drop=True)
            view.index = view.index + 1
            st.caption(f"종합 점수 = 월간 + (누적-평균)*가중치   |   누적 가중치={cum_w:.3f}, decay={decay:.3f}")
            st.dataframe(
                view[["name", "final_score", "monthly_elo", "cumulative_elo", "W_m", "L_m"]],
                use_container_width=True
            )

    st.divider()
    st.subheader("📌 최근 경기(상위 20)")
    if get_matches_df(conn).empty:
        st.info("경기 기록이 없습니다.")
    else:
        st.dataframe(get_matches_df(conn).head(20)[
            ["id", "played_at", "p1", "p2", "winner", "score", "status", "created_by_handle", "created_at"]
        ], use_container_width=True)


# ----------------------------
# Tab 2: Add my match
# ----------------------------
with tabs[1]:
    st.subheader("➕ 내 경기 추가")

    if not actor:
        st.warning("사이드바에서 먼저 로그인하세요.")
    else:
        user = get_user(conn, actor)
        if not user:
            st.error("유저 정보를 찾을 수 없습니다.")
        else:
            pid = user.get("player_id")
            if pid is None:
                st.info("이 계정은 선수와 연결되어 있지 않습니다.\n\n"
                        "✅ admin 계정은 관리 전용입니다.\n"
                        "경기 입력은 '실명=선수명'으로 등록한 개인 계정으로 해주세요.")
            else:
                my_pid = int(pid)
                my_name = conn.execute("SELECT name FROM players WHERE id=?;", (my_pid,)).fetchone()[0]
                st.info(f"내 선수(고정): **{my_name}**")

                players_df = get_players_df(conn)
                if players_df[players_df["active"] == 1].shape[0] < 2:
                    st.info("active 선수 2명 이상이 필요합니다. 관리자에게 요청하세요.")
                else:
                    opp_df = players_df[(players_df["active"] == 1) & (players_df["id"] != my_pid)][["id", "name"]].sort_values("name")
                    opp_map = dict(zip(opp_df["name"], opp_df["id"]))
                    opp_name = st.selectbox("상대 선택", list(opp_map.keys()))
                    opp_id = int(opp_map[opp_name])

                    played_at = st.date_input("날짜", value=date.today()).isoformat()
                    winner = st.radio("승자 선택", options=[my_name, opp_name], horizontal=True)
                    winner_is_me = (winner == my_name)
                    score = st.text_input("스코어(선택)", placeholder="예: 6-4 3-6 10-8")
                    note = st.text_input("메모(선택)", placeholder="예: 실내 2번코트")

                    if st.button("경기 저장"):
                        ok, msg = record_match(conn, actor, played_at, opp_id, winner_is_me, score.strip(), note.strip())
                        (st.success if ok else st.error)(msg)
                        if ok:
                            # update ratings
                            ensure_month_initialized(conn, date.today())
                            recompute_all_ratings(conn)
                            recompute_monthly_ratings(conn, current_month)
                            st.info("누적/월간 Elo를 자동 재계산했습니다. 랭킹 탭에서 확인하세요.")


# ----------------------------
# Tab 3: My records
# ----------------------------
with tabs[2]:
    st.subheader("🧾 내 기록 (수정 / 무효 / 복구)")
    st.caption("작성자는 입력 후 24시간 이내만 가능, 이후는 관리자만 가능합니다.")

    if not actor:
        st.warning("사이드바에서 먼저 로그인하세요.")
    else:
        user = get_user(conn, actor)
        if not user:
            st.error("유저 정보를 찾을 수 없습니다.")
        else:
            pid = user.get("player_id")
            if pid is None:
                st.info("관리자 계정은 관리 전용입니다.\n\n"
                        "개인 계정(선수 바인딩)으로 로그인하면 내 기록을 볼 수 있어요.")
            else:
                my_pid = int(pid)
                matches_df = get_matches_df(conn)

                if matches_df.empty:
                    st.info("아직 경기 기록이 없습니다.")
                else:
                    df = matches_df[(matches_df["created_by_handle"] == actor) &
                                    ((matches_df["p1_id"] == my_pid) | (matches_df["p2_id"] == my_pid))]

                    if df.empty:
                        st.info("내가 입력한 내 경기 기록이 없습니다.")
                    else:
                        show_cols = ["id", "played_at", "p1", "p2", "winner", "score", "status",
                                     "created_at", "voided_at", "voided_by_handle"]
                        st.dataframe(df[show_cols], use_container_width=True)

                        st.divider()
                        st.write("### ✏️ 수정 / 🗑️ 무효 / ✅ 복구")
                        mid = st.number_input("대상 match id", min_value=1, step=1)

                        cur = conn.execute("""
                            SELECT id, played_at, p1_id, p2_id, winner_id, score, note, status, created_by_handle, created_at
                            FROM matches WHERE id=?;
                        """, (int(mid),))
                        mrow = cur.fetchone()

                        if not mrow:
                            st.info("위 테이블에서 match id를 입력해주세요.")
                        else:
                            _id, played_at0, p1_id0, p2_id0, winner_id0, score0, note0, status0, created_by0, created_at0 = mrow
                            p1_id0 = int(p1_id0); p2_id0 = int(p2_id0); winner_id0 = int(winner_id0)

                            if created_by0 != actor or my_pid not in (p1_id0, p2_id0):
                                st.error("이 match id는 '내가 입력한 내 경기'가 아닙니다.")
                            else:
                                players_df = get_players_df(conn)
                                opp_df = players_df[(players_df["active"] == 1) & (players_df["id"] != my_pid)][["id", "name"]].sort_values("name")
                                opp_map = dict(zip(opp_df["name"], opp_df["id"]))

                                current_opp_id = p2_id0 if p1_id0 == my_pid else p1_id0
                                current_opp_name = conn.execute("SELECT name FROM players WHERE id=?;", (current_opp_id,)).fetchone()[0]
                                my_name = conn.execute("SELECT name FROM players WHERE id=?;", (my_pid,)).fetchone()[0]

                                c1, c2 = st.columns([1.0, 1.0])
                                with c1:
                                    new_played_at = st.date_input("새 날짜", value=datetime.strptime(played_at0, "%Y-%m-%d").date()).isoformat()
                                    keys = list(opp_map.keys())
                                    default_idx = keys.index(current_opp_name) if current_opp_name in keys else 0
                                    new_opp_name = st.selectbox("새 상대", keys, index=default_idx)
                                with c2:
                                    winner_choice = st.radio("새 승자", options=[my_name, new_opp_name], horizontal=True,
                                                             index=0 if winner_id0 == my_pid else 1)
                                    new_score = st.text_input("새 스코어", value=score0 or "")
                                    new_note = st.text_input("새 메모", value=note0 or "")

                                colA, colB, colC = st.columns(3)
                                with colA:
                                    if st.button("수정 저장"):
                                        ok, msg = update_match(
                                            conn,
                                            match_id=int(mid),
                                            actor_handle=actor,
                                            new_played_at=new_played_at,
                                            new_opp_id=int(opp_map[new_opp_name]),
                                            winner_is_me=(winner_choice == my_name),
                                            new_score=new_score.strip(),
                                            new_note=new_note.strip()
                                        )
                                        (st.success if ok else st.error)(msg)
                                        if ok:
                                            ensure_month_initialized(conn, date.today())
                                            recompute_all_ratings(conn)
                                            recompute_monthly_ratings(conn, current_month)
                                            st.info("누적/월간 Elo 재계산 완료.")
                                with colB:
                                    if st.button("무효 처리"):
                                        ok, msg = void_or_restore_match(conn, int(mid), actor_handle=actor, make_void=True)
                                        (st.success if ok else st.error)(msg)
                                        if ok:
                                            ensure_month_initialized(conn, date.today())
                                            recompute_all_ratings(conn)
                                            recompute_monthly_ratings(conn, current_month)
                                            st.info("누적/월간 Elo 재계산 완료.")
                                with colC:
                                    if st.button("복구 처리"):
                                        ok, msg = void_or_restore_match(conn, int(mid), actor_handle=actor, make_void=False)
                                        (st.success if ok else st.error)(msg)
                                        if ok:
                                            ensure_month_initialized(conn, date.today())
                                            recompute_all_ratings(conn)
                                            recompute_monthly_ratings(conn, current_month)
                                            st.info("누적/월간 Elo 재계산 완료.")


# ----------------------------
# Tab 4: Admin
# ----------------------------
if role == "admin":
    with tabs[3]:
        st.subheader("🛠️ 관리자(관리자 로그인 시에만 표시)")
        st.caption("admin1204는 관리 전용 계정입니다. 경기 입력은 개인 계정으로 하세요.")

        st.divider()
        st.write("## ⚙️ 시스템 설정 (관리자만)")

        mean_elo = st.number_input("Mean Elo", value=float(get_setting(conn, "mean_elo", float)), step=10.0)
        k_factor = st.number_input("K-factor", value=float(get_setting(conn, "k_factor", float)),
                                   min_value=8.0, max_value=64.0, step=1.0)

        st.write("### 🧮 종합 랭킹 가중치(ATP 느낌)")
        cum_w = st.number_input("현재 누적 가중치(cumulative_weight)", value=float(get_setting(conn, "cumulative_weight", float)),
                                min_value=0.0, max_value=10.0, step=0.05)
        decay = st.number_input("매달 감쇠율(cumulative_decay)", value=float(get_setting(conn, "cumulative_decay", float)),
                                min_value=0.10, max_value=0.99, step=0.01, format="%.2f")

        if st.button("설정 저장"):
            set_setting(conn, "mean_elo", mean_elo)
            set_setting(conn, "k_factor", k_factor)
            set_setting(conn, "cumulative_weight", cum_w)
            set_setting(conn, "cumulative_decay", decay)
            st.success("설정 저장 완료")

        colx, coly = st.columns(2)
        with colx:
            if st.button("이번 달 누적 가중치 1회 갱신(수동)"):
                ok, msg = monthly_weight_tick(conn, date.today())
                (st.success if ok else st.info)(msg)
        with coly:
            if st.button("누적 가중치 초기화(=1.0)"):
                set_setting(conn, "cumulative_weight", 1.0)
                st.success("cumulative_weight를 1.0으로 초기화했습니다.")

        st.divider()
        st.write("## 🔁 Elo 재계산(관리자)")
        c1, c2 = st.columns(2)
        with c1:
            if st.button("누적 Elo 전체 재계산"):
                recompute_all_ratings(conn)
                st.success("누적 재계산 완료!")
        with c2:
            if st.button("이번 달 월간 Elo 재계산"):
                ensure_month_initialized(conn, date.today())
                recompute_monthly_ratings(conn, current_month)
                st.success(f"월간 재계산 완료! ({current_month})")

        st.divider()
        st.write("## 👤 사용자 목록")
        st.dataframe(get_users_df(conn), use_container_width=True)

        st.divider()
        st.write("## ➕ 선수 추가 (신규는 평균 Elo로 시작)")
        new_player = st.text_input("선수 이름", placeholder="예: 홍길동")
        use_seed = st.checkbox("초기 시드(선택, 초기 16명 등록용)", value=False)
        seed_rank = st.number_input("시드 순위", min_value=1, max_value=999, value=1, step=1) if use_seed else None

        if st.button("선수 추가"):
            ok, msg = add_player(conn, new_player, seed_rank if use_seed else None)
            (st.success if ok else st.error)(msg)
            if ok:
                ensure_month_initialized(conn, date.today())

        st.divider()
        st.write("## ✅/⛔ 선수 활성/비활성")
        p = get_players_df(conn)
        st.dataframe(p[["id", "name", "seed_rank", "elo", "active"]], use_container_width=True)
        pid = st.number_input("player id", min_value=1, step=1)
        c1, c2 = st.columns(2)
        with c1:
            if st.button("활성화"):
                set_player_active(conn, int(pid), True)
                ensure_month_initialized(conn, date.today())
                st.success("활성화 완료")
        with c2:
            if st.button("비활성화"):
                set_player_active(conn, int(pid), False)
                st.success("비활성화 완료")

        st.divider()
        st.write("## 🧩 초기 16명 시드 자동 등록(원클릭)")
        st.caption("이미 등록된 이름은 건너뜁니다. 등록 후 누적/월간 재계산까지 자동 수행됩니다.")
        seed_list = [
            (1, "백영빈"), (2, "주예훈"), (3, "카나에"), (4, "서정욱"),
            (5, "나승준"), (6, "권오기"), (7, "강경필"), (8, "김도훈"),
            (9, "고정훈"), (10, "송동진"), (11, "박정훈"), (12, "이예준"),
            (13, "김수환"), (14, "강승구"), (15, "권도희"), (16, "김해든"),
        ]
        if st.button("시드 16명 등록"):
            added = 0
            skipped = 0
            for r, name in seed_list:
                ok, _ = add_player(conn, name, r)
                if ok:
                    added += 1
                else:
                    skipped += 1

            ensure_month_initialized(conn, date.today())
            recompute_all_ratings(conn)
            recompute_monthly_ratings(conn, current_month)
            st.success(f"완료: 추가 {added}명 / 건너뜀 {skipped}명 + 누적/월간 재계산 완료")

        # Backup/Restore admin-only
        admin_backup_restore_ui()

st.caption("베타 웹앱: 등록(실명+아이디) → 로그인(아이디만). 월간/종합 랭킹은 이번 달 참가자만 표시됩니다.")

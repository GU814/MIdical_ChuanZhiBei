"""
数据库迁移模块 - 版本化 schema 管理

设计:
- schema_migrations 表记录已执行迁移版本
- 每个 migrate_vN() 幂等(CREATE TABLE IF NOT EXISTS / ALTER TABLE ADD COLUMN 前检查)
- patients_info 现有表通过 ALTER TABLE 增量加列,保留旧数据

迁移版本说明:
- v1: 新建 users / consultation_sessions / user_keys / audit_logs / share_links
- v2: patients_info 增加 user_id 外键 + chief_complaint_preview
- v3: family_members / feedback(P2 预留表,空实现)
- v5: 全新库补建 patients_info(v2 全新库会跳过,故单独兜底)
- v6: 修复 v5 建表缺陷 —— created_at 缺 DEFAULT,而 repositories 的 INSERT 不含该列,
      每次保存必现 NOT NULL 约束失败(报告在聊天可见但「就诊记录」永远为空),重建表补默认值
- v7: users 增加登录资料列 profile_age / profile_gender(供新会话预填,避免跨会话重复询问)
- v11: consultation_sessions 增加 profile_snapshot(记录哪些基本信息来自个人资料,
       用于「资料更新后安全同步」:患者口述过的字段永不被资料覆盖)
- v12: 新增 session_messages(逐条消息落库,替代整段 conversation_history 覆盖写),
       并给 consultation_sessions 增加 history_summary / summary_upto_turn
       (滚动摘要,解决「窗口只有 6 轮、早期信息永久滑出」)
- v13: consultation_sessions 增加 stage_turns(阶段内回合计数持久化)。
       原先该计数只在内存,重启/缓存淘汰后归零,STAGE_MAX_TURNS 的
       「防死锁无条件推进」会被推迟,阶段更容易卡住。
- v14: 新增 emergency_events(紧急求助事件日志)。支撑「60 秒幂等」跨重启有效、
       短信按小时限流可统计、家属侧未读求助列表有稳定主键、事件明细可追溯。
- v15: 新增用药管理三表(medication_plans / medication_logs / medication_reminders)。
       独立建表,不改动 reminders 既有语义 —— 复诊提醒链路完全复用原表,
       避免用药提醒的排程逻辑与现有订阅消息互相污染。
"""

import logging
import sqlite3

from app.db.connection import get_conn, ensure_db_dir

logger = logging.getLogger(__name__)


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """检查表中是否已存在某列(ALTER TABLE ADD COLUMN 前的幂等检查)"""
    cur = conn.execute(f"PRAGMA table_info({table})")
    return any(row[1] == column for row in cur.fetchall())


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    )
    return cur.fetchone() is not None


def _ensure_migrations_table(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _applied_versions(conn: sqlite3.Connection) -> set:
    _ensure_migrations_table(conn)
    cur = conn.execute("SELECT version FROM schema_migrations")
    return {row[0] for row in cur.fetchall()}


def _mark_applied(conn: sqlite3.Connection, version: int):
    from datetime import datetime
    conn.execute(
        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
        (version, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()


# ==================== 迁移实现 ====================

def migrate_v1(conn: sqlite3.Connection):
    """新建核心表:users / consultation_sessions / user_keys / audit_logs / share_links"""

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY AUTOINCREMENT,
            openid TEXT UNIQUE NOT NULL,
            union_id TEXT,
            nickname TEXT,
            avatar_url TEXT,
            phone TEXT,
            status TEXT DEFAULT 'active',
            created_at TEXT NOT NULL,
            last_login_at TEXT
        )
        """
    )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_openid ON users(openid)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS consultation_sessions (
            session_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            stage INTEGER NOT NULL DEFAULT 1,
            patient_name TEXT,
            patient_gender TEXT,
            patient_age INTEGER,
            chief_complaint TEXT,
            present_illness TEXT,
            past_history TEXT,
            personal_history TEXT,
            family_history TEXT,
            system_review TEXT,
            diagnosis TEXT,
            conversation_history TEXT,
            is_complete INTEGER NOT NULL DEFAULT 0,
            report TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_user_updated "
        "ON consultation_sessions(user_id, updated_at DESC)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_keys (
            user_id INTEGER PRIMARY KEY,
            encrypted_dek TEXT NOT NULL,
            kek_version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            rotated_at TEXT,
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            action TEXT NOT NULL,
            resource_type TEXT,
            resource_id TEXT,
            ip TEXT,
            ua TEXT,
            status TEXT,
            timestamp TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_user_time "
        "ON audit_logs(user_id, timestamp DESC)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS share_links (
            token TEXT PRIMARY KEY,
            record_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL,
            max_views INTEGER DEFAULT 0,
            view_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY(record_id) REFERENCES patients_info(id) ON DELETE CASCADE,
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_share_record ON share_links(record_id)"
    )
    conn.commit()


def migrate_v2(conn: sqlite3.Connection):
    """patients_info 增加 user_id 外键 + chief_complaint_preview 列(增量,保留旧数据)"""

    if not _table_exists(conn, "patients_info"):
        logger.info("patients_info 表不存在(全新库),跳过 v2 增量改造")
        return

    if not _column_exists(conn, "patients_info", "user_id"):
        # 旧表无 user_id,新增列(默认 0,后续归属到迁移用户或保留为遗留数据)
        conn.execute("ALTER TABLE patients_info ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0")
        logger.info("patients_info 已增加 user_id 列")

    if not _column_exists(conn, "patients_info", "chief_complaint_preview"):
        # 非密文前 20 字,供列表展示/搜索(密文无法 SQL LIKE)
        conn.execute("ALTER TABLE patients_info ADD COLUMN chief_complaint_preview TEXT")
        logger.info("patients_info 已增加 chief_complaint_preview 列")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_records_user_date "
        "ON patients_info(user_id, visit_date DESC)"
    )
    conn.commit()


def migrate_v3(conn: sqlite3.Connection):
    """P2 预留表:family_members / feedback"""

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS family_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            member_name TEXT NOT NULL,
            relationship TEXT,
            gender TEXT,
            birth_date TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            session_id TEXT,
            content TEXT,
            rating INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.commit()


def migrate_v4(conn: sqlite3.Connection):
    """P2/P3 业务表:user_locations(地理位置) / user_subscriptions(订阅授权) / reminders(提醒)"""

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            address TEXT,
            latitude REAL,
            longitude REAL,
            is_default INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_loc_user ON user_locations(user_id)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            template_id TEXT NOT NULL,
            scene TEXT,
            authorized_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'authorized',
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_user_tpl ON "
        "user_subscriptions(user_id, template_id)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            template_id TEXT NOT NULL,
            data_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'scheduled',
            scheduled_at TEXT NOT NULL,
            sent_at TEXT,
            fail_reason TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reminder_status ON reminders(status, scheduled_at)"
    )
    conn.commit()


def migrate_v5(conn: sqlite3.Connection):
    """全新库补建 patients_info(历史就诊记录主表)

    v2 只做增量 ALTER,全新库(表不存在)时直接跳过,导致 patients_info 永远缺失,
    而 repositories 对它的读写不受迁移保护 → 新增本迁移兜底建表。
    """

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS patients_info (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            patient_name TEXT,
            patient_gender TEXT,
            patient_age INTEGER DEFAULT 0,
            chief_complaint TEXT,
            present_illness TEXT,
            past_history TEXT,
            system_review TEXT,
            personal_history TEXT,
            family_history TEXT,
            diagnosis TEXT,
            full_report TEXT,
            visit_date TEXT NOT NULL,
            visit_count INTEGER NOT NULL DEFAULT 1,
            chief_complaint_preview TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_records_user_date "
        "ON patients_info(user_id, visit_date DESC)"
    )
    conn.commit()


def migrate_v6(conn: sqlite3.Connection):
    """修复 v5 建表缺陷:patients_info.created_at 缺 DEFAULT

    repositories.save_patient_record 的 INSERT 不包含 created_at,
    若该列 NOT NULL 且无默认值,每次保存都抛 IntegrityError(被上层吞掉),
    表现为:报告在对话里能看到,但「就诊记录」页永远查不到。
    SQLite 不支持修改列默认值,故按标准流程重建表(保留已有数据)。
    """

    if not _table_exists(conn, "patients_info"):
        return

    # 已有默认值则无需处理(全新库由修正后的 v5 直接建对)
    cur = conn.execute("PRAGMA table_info(patients_info)")
    for row in cur.fetchall():
        if row[1] == "created_at" and row[4]:  # row[4] = dflt_value
            return

    logger.info("patients_info.created_at 缺少默认值,重建表修复 ...")

    # 重建期间关闭外键(share_links 引用本表;DDL 在 autocommit 下执行,无未决事务)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(
        """
        CREATE TABLE patients_info_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            patient_name TEXT,
            patient_gender TEXT,
            patient_age INTEGER DEFAULT 0,
            chief_complaint TEXT,
            present_illness TEXT,
            past_history TEXT,
            system_review TEXT,
            personal_history TEXT,
            family_history TEXT,
            diagnosis TEXT,
            full_report TEXT,
            visit_date TEXT NOT NULL,
            visit_count INTEGER NOT NULL DEFAULT 1,
            chief_complaint_preview TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        INSERT INTO patients_info_new(
            id, user_id, patient_name, patient_gender, patient_age,
            chief_complaint, present_illness, past_history, system_review,
            personal_history, family_history, diagnosis, full_report,
            visit_date, visit_count, chief_complaint_preview, created_at
        )
        SELECT
            id, user_id, patient_name, patient_gender, patient_age,
            chief_complaint, present_illness, past_history, system_review,
            personal_history, family_history, diagnosis, full_report,
            visit_date, visit_count, chief_complaint_preview, created_at
        FROM patients_info
        """
    )
    conn.execute("DROP TABLE patients_info")
    conn.execute("ALTER TABLE patients_info_new RENAME TO patients_info")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_records_user_date "
        "ON patients_info(user_id, visit_date DESC)"
    )
    conn.execute("PRAGMA foreign_keys=ON")
    conn.commit()
    logger.info("patients_info 重建完成,created_at 已补默认值")


def migrate_v7(conn: sqlite3.Connection):
    """users 增加登录资料列:profile_age / profile_gender

    登录界面录入的基本信息存到这里;新会话创建时预填进 ConsultationSession,
    使模型不再跨会话重复询问年龄/性别。
    """
    if not _column_exists(conn, "users", "profile_age"):
        conn.execute("ALTER TABLE users ADD COLUMN profile_age INTEGER")
        logger.info("users 已增加 profile_age 列")
    if not _column_exists(conn, "users", "profile_gender"):
        conn.execute("ALTER TABLE users ADD COLUMN profile_gender TEXT")
        logger.info("users 已增加 profile_gender 列")
    conn.commit()


def migrate_v8(conn: sqlite3.Connection):
    """新增 session_steps:保存每一轮问答的推理过程(Thought/Action/Observation)与知识溯源引用。

    独立建表,不改动 consultation_sessions 的既有字段与关联关系;
    text/refs/sentences/args 含患者原话与病史片段,由 service 层加密后写入。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_steps (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER NOT NULL,
            session_id    TEXT NOT NULL,
            turn_index    INTEGER NOT NULL,
            seq           INTEGER NOT NULL,
            step_type     TEXT NOT NULL,          -- note/thought/action/observation/final/fallback
            status        TEXT,                   -- ok/error/timeout/skipped
            branch        TEXT,                   -- direct_qa / intake
            tool          TEXT,
            args_json     TEXT,                   -- 加密(action 参数)
            text          TEXT,                   -- 加密(步骤正文/摘要)
            refs_json     TEXT,                   -- 加密(知识溯源引用)
            sentences_json TEXT,                  -- 加密(句子级溯源结果)
            elapsed_ms    INTEGER,
            ts            TEXT,
            fallback_reason TEXT,
            created_at    TEXT NOT NULL,
            UNIQUE(session_id, turn_index, seq)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_steps_session "
        "ON session_steps(session_id, turn_index)"
    )
    conn.commit()


def migrate_v9(conn: sqlite3.Connection):
    """家庭成员功能落地:在 v3 的 family_members 骨架上补齐业务字段。

    v3 仅建了 姓名/关系/性别/生日 四列(空实现)。本迁移增量加列(幂等),
    新增:微信号绑定、状态共享开关、紧急联系人/推送开关、邀请绑定流转、地址共享。
    不改动既有列,旧数据(若有)保持兼容。
    """
    new_cols = [
        ("member_openid", "TEXT"),          # 家庭成员微信号(openid),紧急推送目标
        ("member_user_id", "INTEGER"),       # 若该成员也是本 App 用户,关联其 user_id
        ("phone", "TEXT"),                  # 联系电话(展示/备用)
        ("can_view_status", "INTEGER NOT NULL DEFAULT 1"),   # 可否查看用户状态
        ("emergency_contact", "INTEGER NOT NULL DEFAULT 0"), # 是否紧急联系人
        ("notify_on_emergency", "INTEGER NOT NULL DEFAULT 1"),  # 重大情况是否推送
        ("address_shared", "INTEGER NOT NULL DEFAULT 1"),      # 推送时是否附带用户地址
        ("invite_token", "TEXT"),           # 绑定邀请令牌
        ("invite_status", "TEXT NOT NULL DEFAULT 'pending'"),  # pending(待绑定)/bound(已绑定)
        ("bound_at", "TEXT"),               # 绑定完成时间
        ("updated_at", "TEXT"),             # 最后更新时间
    ]
    for col, dtype in new_cols:
        if not _column_exists(conn, "family_members", col):
            conn.execute(f"ALTER TABLE family_members ADD COLUMN {col} {dtype}")
            logger.info(f"family_members 已增加列 {col}")
    conn.commit()


def migrate_v10(conn: sqlite3.Connection):
    """家庭成员微信绑定可视化:family_members 增加 wx_nickname 列。

    需求①:家庭成员绑定各自微信账号,前端需展示「已绑定微信:昵称」。
    member_openid 已存微信号标识,本迁移补充昵称(便于展示,不强制唯一)。
    """
    if not _column_exists(conn, "family_members", "wx_nickname"):
        conn.execute("ALTER TABLE family_members ADD COLUMN wx_nickname TEXT")
        logger.info("family_members 已增加列 wx_nickname")
    conn.commit()


def migrate_v11(conn: sqlite3.Connection):
    """会话增加 profile_snapshot 列:记录「哪些基本信息是来自个人资料页的」。

    为什么需要它:个人资料(昵称/性别/年龄)会随用户编辑而变化,而会话里的
    patient_name/gender/age 可能是三种来源——资料预填、患者口述、模型抽取。
    只有记住"上一次是拿哪个资料值填进去的",才能在资料更新时安全同步:
    当前值仍等于快照值 → 说明患者没改过 → 可以跟随资料更新;
    当前值不等于快照值 → 说明患者自己说过 → 永不覆盖(患者口述优先)。

    存 JSON 字符串(含姓名,已列入 SESSION_SENSITIVE_FIELDS 一并加密)。
    """
    if not _column_exists(conn, "consultation_sessions", "profile_snapshot"):
        conn.execute("ALTER TABLE consultation_sessions ADD COLUMN profile_snapshot TEXT")
        logger.info("consultation_sessions 已增加 profile_snapshot 列")
    conn.commit()


def migrate_v12(conn: sqlite3.Connection):
    """逐条消息表 + 滚动摘要列。

    为什么需要它:
    1) 原先整段对话以 JSON 存在 consultation_sessions.conversation_history 一列,
       每次 persist 都是「整行覆盖」——断线会丢助手消息、并发会 last-write-wins,
       且无法按轮次增量读取;
    2) 历史窗口原先只按条数裁剪(12 条 ≈ 6 轮),早期轮次滑出后没有任何通道找回,
       表现为「反复询问已经回答过的问题」。session_messages 让按轮读取与
       「滑出轮次 → 摘要」成为可能。

    content 由 service 层加密后写入(与其它敏感字段一致的 AES-256-GCM)。
    UNIQUE(session_id, turn_index, role, kind) 保证重试幂等(INSERT OR IGNORE)。
    """
    if not _table_exists(conn, "session_messages"):
        conn.execute(
            """
            CREATE TABLE session_messages (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id  TEXT NOT NULL,
                user_id     INTEGER NOT NULL,
                turn_index  INTEGER NOT NULL,
                role        TEXT NOT NULL,
                kind        TEXT NOT NULL DEFAULT 'chat',
                content     TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                UNIQUE(session_id, turn_index, role, kind)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_session ON session_messages(session_id, turn_index)"
        )
        logger.info("已创建 session_messages 表")

    if not _column_exists(conn, "consultation_sessions", "history_summary"):
        conn.execute("ALTER TABLE consultation_sessions ADD COLUMN history_summary TEXT")
        logger.info("consultation_sessions 已增加列 history_summary")
    if not _column_exists(conn, "consultation_sessions", "summary_upto_turn"):
        conn.execute(
            "ALTER TABLE consultation_sessions ADD COLUMN summary_upto_turn INTEGER DEFAULT 0"
        )
        logger.info("consultation_sessions 已增加列 summary_upto_turn")
    conn.commit()


def migrate_v13(conn: sqlite3.Connection):
    """阶段内回合计数持久化(stage_turns)。

    `_stage_turns` 原先只在内存:服务重启或缓存淘汰后归零,
    `STAGE_MIN_TURNS` / `STAGE_MAX_TURNS` 的推进判定相当于被重置,
    「超时无条件推进」要重新数几轮 —— 表现为阶段卡住、反复问同一类问题。
    """
    if not _column_exists(conn, "consultation_sessions", "stage_turns"):
        conn.execute(
            "ALTER TABLE consultation_sessions ADD COLUMN stage_turns INTEGER DEFAULT 0"
        )
        logger.info("consultation_sessions 已增加列 stage_turns")
    conn.commit()


def migrate_v14(conn: sqlite3.Connection):
    """紧急求助事件日志(emergency_events)。

    为什么必须落库,而不是只靠内存:
    1) 「60 秒内重复触发只发一次」原先只能存进程内存,服务一重启就失效,
       误触/双击会真的把家属轰炸两遍;
    2) 短信按小时限流需要按用户统计历史条数(见 sms_count);
    3) 家属侧后续要做「未读求助」列表,需要稳定的 event_id 主键;
    4) 事件明细(每个人走订阅还是短信、失败原因)是事后追责的唯一依据。

    symptom / emergency_text 含健康信息,由 service 层用 crypto.encrypt_field 加密后写入;
    channel_summary 只存 member_id/渠道/状态,不含手机号。
    dedupe_key 建唯一索引,让「同键重复写入」在数据库层直接失效(不依赖应用判断)。
    """
    if not _table_exists(conn, "emergency_events"):
        conn.execute(
            """
            CREATE TABLE emergency_events (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id           INTEGER NOT NULL,
                trigger_source    TEXT NOT NULL DEFAULT 'page',
                symptom_enc       TEXT,
                emergency_text_enc TEXT,
                latitude          REAL,
                longitude         REAL,
                address           TEXT,
                target_count      INTEGER DEFAULT 0,
                delivered_count   INTEGER DEFAULT 0,
                failed_count      INTEGER DEFAULT 0,
                skipped_count     INTEGER DEFAULT 0,
                sms_count         INTEGER DEFAULT 0,
                channel_summary   TEXT,
                dedupe_key        TEXT,
                created_at        TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
            """
        )
        logger.info("已创建 emergency_events 表")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_emergency_user_time "
        "ON emergency_events(user_id, created_at DESC)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_emergency_dedupe "
        "ON emergency_events(dedupe_key)"
    )
    conn.commit()


def migrate_v15(conn: sqlite3.Connection):
    """用药管理三表:medication_plans / medication_logs / medication_reminders。

    为什么另起三张表,而不是复用 v4 的 reminders:
    reminders 是「订阅消息发送队列」,字段只有 template_id / data_json / status,
    被复诊提醒(consult_done)独占使用。用药提醒需要绑定方案、计划日期、计划时点,
    且要按 (plan, date, time) 幂等 —— 塞进 reminders 只能把语义编码进 data_json,
    既无法建唯一索引,也会让两条链路的排程互相干扰。故独立建表。

    敏感字段(drug_name_enc / instructions_enc / note_enc)由 service 层用
    crypto.encrypt_field 加密后写入;drug_name_preview 保留明文前若干字,
    供列表展示与关键词检索(密文无法 SQL LIKE,与 patients_info 的处理一致)。

    status 取值:
      plans  —— active(进行中) / paused(已暂停) / finished(已结束) / deleted(已删除,软删)
      logs   —— taken(已服) / skipped(跳过)
      reminders —— pending / sent / failed / cancelled
    """

    if not _table_exists(conn, "medication_plans"):
        conn.execute(
            """
            CREATE TABLE medication_plans (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id           INTEGER NOT NULL,
                drug_name_enc     TEXT NOT NULL,
                drug_name_preview TEXT NOT NULL,
                dosage_value      REAL,
                dosage_unit       TEXT,
                frequency_type    TEXT NOT NULL DEFAULT 'daily',
                times_json        TEXT NOT NULL DEFAULT '[]',
                weekdays_json     TEXT NOT NULL DEFAULT '[]',
                interval_days     INTEGER NOT NULL DEFAULT 1,
                meal_relation     TEXT NOT NULL DEFAULT 'none',
                start_date        TEXT NOT NULL,
                end_date          TEXT,
                instructions_enc  TEXT,
                status            TEXT NOT NULL DEFAULT 'active',
                reminder_enabled  INTEGER NOT NULL DEFAULT 1,
                paused_at         TEXT,
                finished_at       TEXT,
                deleted_at        TEXT,
                created_at        TEXT NOT NULL,
                updated_at        TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
            """
        )
        logger.info("已创建 medication_plans 表")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_med_plan_user_status "
        "ON medication_plans(user_id, status, updated_at DESC)"
    )

    if not _table_exists(conn, "medication_logs"):
        conn.execute(
            """
            CREATE TABLE medication_logs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id       INTEGER NOT NULL,
                plan_id       INTEGER NOT NULL,
                plan_date     TEXT NOT NULL,
                plan_time     TEXT NOT NULL,
                action        TEXT NOT NULL,
                dosage_value  REAL,
                dosage_unit   TEXT,
                note_enc      TEXT,
                recorded_at   TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                UNIQUE(user_id, plan_id, plan_date, plan_time),
                FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE,
                FOREIGN KEY(plan_id) REFERENCES medication_plans(id) ON DELETE CASCADE
            )
            """
        )
        logger.info("已创建 medication_logs 表")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_med_log_user_date "
        "ON medication_logs(user_id, plan_date DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_med_log_plan "
        "ON medication_logs(plan_id, plan_date DESC)"
    )

    if not _table_exists(conn, "medication_reminders"):
        conn.execute(
            """
            CREATE TABLE medication_reminders (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL,
                plan_id      INTEGER NOT NULL,
                plan_date    TEXT NOT NULL,
                plan_time    TEXT NOT NULL,
                scheduled_at TEXT NOT NULL,
                channel      TEXT NOT NULL DEFAULT 'inapp',
                status       TEXT NOT NULL DEFAULT 'pending',
                attempts     INTEGER NOT NULL DEFAULT 0,
                sent_at      TEXT,
                fail_reason  TEXT,
                created_at   TEXT NOT NULL,
                UNIQUE(plan_id, plan_date, plan_time),
                FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE,
                FOREIGN KEY(plan_id) REFERENCES medication_plans(id) ON DELETE CASCADE
            )
            """
        )
        logger.info("已创建 medication_reminders 表")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_med_rem_due "
        "ON medication_reminders(status, scheduled_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_med_rem_user "
        "ON medication_reminders(user_id, plan_date)"
    )
    conn.commit()


# 迁移注册表:(version, function)
_MIGRATIONS = [
    (1, migrate_v1),
    (2, migrate_v2),
    (3, migrate_v3),
    (4, migrate_v4),
    (5, migrate_v5),
    (6, migrate_v6),
    (7, migrate_v7),
    (8, migrate_v8),
    (9, migrate_v9),
    (10, migrate_v10),
    (11, migrate_v11),
    (12, migrate_v12),
    (13, migrate_v13),
    (14, migrate_v14),
    (15, migrate_v15),
]


def run_migrations():
    """执行所有未应用的迁移"""
    ensure_db_dir()
    with get_conn() as conn:
        applied = _applied_versions(conn)
        for version, func in _MIGRATIONS:
            if version in applied:
                continue
            logger.info(f"执行数据库迁移 v{version} ...")
            func(conn)
            _mark_applied(conn, version)
            logger.info(f"数据库迁移 v{version} 完成")
    logger.info(f"数据库迁移完成,已应用版本: {sorted(applied | {v for v, _ in _MIGRATIONS})}")

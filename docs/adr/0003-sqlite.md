# ADR-0003：SQLite + 显式事务，不上 ORM

- 状态：已采纳
- 日期：2026-11-26

## 决策

- 存储：SQLite（WAL 模式）
- 访问：`sqlite3` 裸 SQL，不使用 SQLAlchemy / SQLModel
- 事务：`isolation_level=None` + 显式 `BEGIN IMMEDIATE`

## 理由

1. **要讲的正是事务语义**：领取任务的原子性、`rowcount` 判定、写锁范围——ORM 会藏掉这些
2. **零依赖**：`sqlite3` 是标准库，仓库 clone 下来直接能跑，CI 不需要装包
3. **WAL 够用**：读写并发在本项目量级完全够；`busy_timeout=30s` 处理短暂锁冲突

## 代价

- 手写 SQL 更容易出错 → 用测试兜（17 个用例覆盖状态机、租约、幂等、恢复）
- 迁移要手写 → 目前只有初始 schema；后续用 `PRAGMA user_version` 做版本号
- 类型安全靠 dataclass 手工映射（`Task.from_row` / `Run.from_row`）

## 何时换

需要多机、需要高并发写、或数据量超过单文件舒适区（~GB）时，换 Postgres：

- `claim` 换成 `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED) RETURNING *`
- 其余 schema 基本可平移
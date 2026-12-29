# Changelog

## v1.2.0 - 2026-12-29

- 新增 refresh token 支持：账号 JSON 读取 `refresh` / `refreshToken` / `refresh_token`，行内支持 `备注|JWT|refresh_token`。
- JWT 已过期（本地解 `exp`）或接口返回 401 时，调用 `POST /api/v1/auth/refresh`（`{"refresh_token": ...}`）换新会话并重试一次；轮换后的 refresh token 仅本次运行内使用。
- 新增离线测试：refresh token 解析、JWT 过期判断、401 续期重试、过期前主动续期、无 refresh token 时按 401 处理。

## v1.1.0 - 2026-12-18

- 任务中心补全：每日签到之外新增转盘抽奖、开盲盒、邀请返利转入余额、福利中心状态查询。
- 新增 `--tasks` / `--skip-tasks` / `--max-loops` 参数与 `XINGCHI_TASKS` / `XINGCHI_SKIP_TASKS` / `XINGCHI_MAX_TASK_LOOPS` 环境变量。
- 每个账号输出新增 `tasks[]` 与 `reward_total`；`--query` 只读查询所有任务状态，不发送任何 POST。
- 抽奖/开盲盒/返利转入均按服务端返回的次数与额度循环执行，遇到无机会/次数用完/上游繁忙会中性停止并记录原因。
- 补充任务中心离线单测（全流程、只读查询、无机会、繁忙、盲盒、返利、404 跳过）。

## v1.0.0 - 2026-11-24

- Added the standalone Xingchi daily check-in script.
- Added multi-account parsing, token redaction, JSONL results, and summary output.
- Added strict GET -> POST -> GET status readback around every claim.
- Added neutral handling for already-claimed responses and explicit inactive,
  authentication, malformed-response, and unconfirmed outcomes.
- Added optional PushPlus, Bark, WeCom, DingTalk, and generic webhook notifications.
- Added offline tests, GitHub Actions, MIT licensing, usage policy, third-party
  notices, six-language documentation, and donation QR assets.


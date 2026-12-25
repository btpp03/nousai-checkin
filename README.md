# nousai.site 全自动签到

nousai.site 的带 `Free` 字样模型需要每 6 小时在 Discord 签到一次。本仓库用 GitHub Actions 每 6 小时自动执行 `/checkin` 并识别验证码。

## 凭据

`DISCORD_TOKEN` = Discord 用户 token（打开 Discord → F12 → Network → 找任意 `/api/v10/` 请求 → 复制 `Authorization` 值）。

- 主腿：cron-job.org 派发 `repository_dispatch` 到本仓，token 放在 `client_payload.DISCORD_TOKEN`（cron-job.org 加密存储）。
- 也可在仓 Settings → Secrets 建 `DISCORD_TOKEN` 供手动 `workflow_dispatch` 使用。

## 可选

- `DISCORD_PROXY`：出口代理（如住宅代理），py-self 的 HTTP 与 gateway WS 都走该代理。
- `DISCORD_CHANNEL_ID` / `DISCORD_BOT_ID`：默认已指向 nousai.site 的签到频道与机器人。

## 本地跑

```bash
export DISCORD_TOKEN='...'
pip install -r requirements.txt
python3 checkin.py
```

退出码 `0` = 签到成功/已签到有效；`1` = 失败。

# GATEFRONT 枪火军团 · 本地镜像 + 自建后端

纯静态镜像 + 可选的同源后端（静态托管 + 在线接口），数据库为 MySQL。

## 1. 纯静态预览（无后端）
```bash
cd /opt/github/qc/xiangnningm
python3 -m http.server 8123 --bind 127.0.0.1
# 打开 http://127.0.0.1:8123/
```

## 2. 同源后端（静态站 + 在线接口）
依赖：Python ≥ 3.9 + [`pymysql`](https://pypi.org/project/PyMySQL/)
```bash
pip install pymysql
# 连接串：mysql://用户:密码@主机:3306/库名 （密码需 URL 编码，@ 写成 %40）
export GATEFRONT_DB="mysql://root:密码%40@127.0.0.1:3306/gatefront"
python3 server.py 8124
# 打开 http://127.0.0.1:8124/
```
首次启动自动建库建表。**不做数据兜底**：榜单初始为空，玩家加入/提交后逐条写入。

### 接口
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v2/board?scope=all\|week&limit=N&token=` | 榜单 |
| POST | `/api/v2/board` | `{action:"list"\|"join"\|"name", scope, token, nickname, best}` |
| POST | `/api/v2/replay` | 分段提交；头 `X-Run`(64hex) / `X-Preview` / `X-Guest` / `X-Publish` |
| GET | `/standings.json` | 由数据库生成静态快照 |

前端在 **HTTP** 部署下自动调用上述接口（同源）；`file://` 直开提示离线版。
在页面「输入昵称」并开始游戏后，成绩自动提交并更新榜单。

## 3. 部署（systemd + MySQL）
以 `96.44.165.61` 为例，程序放 `/opt/gatefront`：
```bash
pip install pymysql          # 或 apt install python3-pymysql
export GATEFRONT_DB="mysql://root:密码%40@127.0.0.1:3306/gatefront"
python3 server.py 8124
```
`/etc/systemd/system/gatefront.service`：
```ini
[Service]
WorkingDirectory=/opt/gatefront
Environment=GATEFRONT_DB=mysql://root:密码%%40@127.0.0.1:3306/gatefront
ExecStart=/usr/bin/python3 /opt/gatefront/server.py 8124
Restart=always
```
```bash
systemctl daemon-reload && systemctl enable --now gatefront
```
当前实例：http://96.44.165.61:8124/

## 说明 / 与原站协议差异
- 原站为「分段回放 + 本地可验证收据（v1. 票据）」的防作弊协议，完整兼容成本极高。
- 本后端保留前端所需的回执字段与校验语义（`kind/seed/state/frame/ticket/result/saved`），
  状态串原样回显，票据为 `v1.<45hex><JSON>`；未实现密码学签名校验、频率限制与分段重放检测。
- 成绩发布直接采信提交状态中的分数，适合自有部署 / 私人榜单。
- 建议：MySQL 不要对公网开放 3306；前面可加 HTTPS 反代（Caddy/Nginx/OpenResty）。

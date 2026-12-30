# Matrix Stock

库存由人工入库、盘点和订单出库维护；不读取或改写 ERP 的平台库存池。每个获准账号独立管理自己的仓库、货号、订单和库存流水；管理员可审核账号，也只能查看自己的库存。员工可在登录页申请注册，由管理员在 `/admin/` 的用户列表中审核。多个仓库分别记账，同一订单商品可分多次、从不同仓库出库。

## 本地启动

需要 Python 3.12+ 和 `uv`。复制 `.env.example` 为 `.env`，为 `STOCK_SECRET_KEY`、`STOCK_ERP_API_KEY` 和 `STOCK_ADMIN_PASSWORD` 设置独立随机值。`STOCK_ADMIN_USERNAME` 默认为示例中的 `admin`，可自行修改。然后：

```bash
./start.sh test
```

启动时会根据 `.env` 创建管理员；修改其中的管理员密码后重启服务即可更新登录密码。打开 http://127.0.0.1:8020/ 登录。先建立仓库，再人工入库。生产环境应配置 PostgreSQL、HTTPS、`STOCK_DEBUG=0` 和安全密钥；SQLite 仅供本地开发。

生产域名 `stock.matrix-one.tech` 的容器部署和 Nginx Proxy Manager 配置步骤见 [部署指南](docs/production-deploy.md)。

期初库存支持上传 `.xlsx` 或 `.csv`。表头必须包含 `仓库编码`、`货号`、`数量`，可选 `商品名称`；先创建仓库再导入。同一仓库货号只允许导入一次期初库存，之后使用“人工入库”和“盘点调整”。

## 货号标准

库存系统沿用 ERP 的货号：品牌和型号之间使用空格或 `-`，例如 `品牌 型号` 或 `品牌-型号`。ERP 中的 `LocalProduct.sku` 是准确信息来源。期初库存导入、人工入库、盘点和订单同步均使用 ERP 中**相同的完整货号**；库存系统仅去除首尾空白，不转换分隔符，也不把两种写法自动视为同一货号。已有 ERP 货号无需修改。

## ERP 订单接口

ERP 对 `POST /api/orders/` 发送本次自有仓负责的完整备货清单，HTTP 头 `X-Stock-Key` 使用 `STOCK_ERP_API_KEY`。请求只包含库存业务需要的字段，不传客户个人信息：

多 SKU 订单同时传入原订单 SKU 种数 `order_sku_count` 和自有仓备货 SKU 种数 `matched_sku_count`，按原商品去重。只匹配部分时显示「多 SKU · 部分备货（1/3）」等标识，出库清单 `items` 仅包含自有仓负责的货号。后续补货使用递增版本和累计需求数量，保留原有出库记录。旧请求缺少这两个字段时不显示标识。

概览的「优先处理」按订单分组，最多展示 8 单。同一单的待出库货号一起展示，点击「去出库」仅打开这一单，点击货号可定位到该行。在概览和订单待处理页可点击订单号或多 SKU 标签查看订单。可选的 `original_items` 按原 SKU 汇总，只供查看，不会创建出库行或改动库存。老订单未收到新版明细时显示同步提示。

组合 SKU 按子件的仓库货号收单。每项的 `quantity` 已包含组合子件，不再额外累加。可选的 `bundle_components` 数组记录每个子件来源，包含组合货号 `parent_sku`、子件货号 `component_sku`、套数 `parent_quantity`、每套件数 `units_per_bundle` 和本子件总数 `quantity`。同仓库货号的普通件数等于该行总数减去各子件数量之和。

ERP 还必须发送已绑定 Stock 账号的 `X-Stock-User-Id`。订单和只读货号目录都按该账号隔离；相同仓库编码、货号和订单号可在不同账号下分别使用。

```json
{
  "platform": "ozon",
  "store_id": "18",
  "store_name": "示例店铺",
  "order_id": "posting-1001",
  "status": "open",
  "version": 1,
  "order_sku_count": 3,
  "matched_sku_count": 1,
  "ordered_at": "2026-10-01T10:30:00+08:00",
  "original_items": [
    {"sku": "示例品牌-100", "name": "商品一", "quantity": 2, "matched": true, "image_url": ""},
    {"sku": "示例品牌-200", "name": "商品二", "quantity": 1, "matched": false},
    {"sku": "示例品牌-300", "name": "商品三", "quantity": 3, "matched": false}
  ],
  "items": [
    {"sku": "示例品牌-100", "quantity": 2}
  ]
}
```

`status` 为 `open`、`cancelled` 或 `closed`。相同平台、店铺 ID 和订单号的重复快照只更新订单，不会重复扣库存。订单商品按货号汇总。取消订单阻止后续出库，但已实际出库的数量不会自动回滚，退货需要实物入库。当前接口可先用于联调。

ERP 推送时应发送递增的 `version`；相同版本的重复请求不会改写订单，低版本请求会被拒绝。旧的无版本调用仍可用于尚未接入版本控制的订单。

## 历史数据归属

升级时，已有仓库按首笔期初或人工入库的操作账号归属。若数据库只有一个账号，无法判断归属的旧仓库、货号和订单归该账号；多账号情况下无法判断的记录暂不对任何账号开放，避免串号。先备份数据库，再运行迁移；用 `.venv/bin/python manage.py assign_legacy_owner --list` 查看未分配记录，核对后使用 `--user 用户名 --warehouse 仓库ID`、`--order 订单ID` 或 `--item 货号ID` 逐项分配。管理员原有库存仍归管理员本人，不会显示给其他账号。

如需飞书群提醒，在 `.env` 配置 `STOCK_FEISHU_WEBHOOK`，机器人启用了签名校验时再填 `STOCK_FEISHU_SECRET`，然后另开终端运行 `./start.sh test worker`。订单与自有仓库存匹配后，每张订单生成一条通知；失败会重试，订单取消或库存耗尽时不再发送。

## 库存过期提醒

批量入库时“过期时间”可留空，表示新建的库存不过期；库存明细也可随时设置或清除日期。过期时间按“仓库＋货号”保存，同一行库存只有一个日期；再次入库留空时保留该行原有日期，填写日期时更新该行日期。库存备注可在明细中直接修改，原有最近一次人工入库备注会在升级时保留。

在“仓库设置 → 库存到期提醒”按账号填写飞书和／或企业微信机器人 Webhook，并设置多个提前提醒天数（默认 `7,3,1`，可用逗号或斜杠分隔）。飞书机器人若开启签名校验，还需填写签名密钥。运行 `./start.sh test worker`（生产模式 `./start.sh` 自动启动 worker）后，系统从北京时间每天晚上 21:00 起每分钟扫描到期库存；同一货号、仓库、过期日期、提醒节点和通知渠道只发送一次。若服务错过 21:00，恢复后补发当前最近的节点，不连发已经错过的多个节点。发送失败会自动重试，并在仓库设置显示失败原因。没有配置机器人地址时不会发送到期提醒。订单匹配提醒仍沿用原有环境变量配置。

## 出库单号回填 ERP

在 Stock 确认订单出库时填写真实的国内快递单号。Stock 保存单号后，调用 ERP 的 `POST /api/orders/stock-outbound` 回传订单、仓库货号、出库数量和单号。ERP 按操作编号去重，在“订单发货”的国内快递单号栏按货号和数量自动带出；分批出库可对应多个单号，未出库的数量仍待填写。已保存的发货预报由原预报数据管理，不自动覆盖。

在 Stock 的 `.env` 配置 `STOCK_ERP_CALLBACK_URL`，指向 ERP 后端的上述接口，并让两端使用相同的 `STOCK_ERP_API_KEY` / `STOCK_SERVICE_API_KEY`。回传时还会发送订单所属账号的 `X-Stock-User-Id`，ERP 应据此校验绑定关系，避免把不同账号的同号订单混淆。回传失败会保留出库记录；运行 `./start.sh test worker` 可自动重试，期间不会重复扣减库存。生产模式 `./start.sh` 会同时启动 Web 和重试进程。

## 测试

```bash
.venv/bin/python manage.py test stock
.venv/bin/python manage.py check
```

---
name: lazada-my-selection
description: 根据自然语言需求在 Lazada 马来西亚站收集和筛选商品，生成带原链接的 HTML 商品页与可一键下载的 Excel。适用于支持 Python 脚本和浏览器执行的 Agent。
---

# Lazada 马来西亚选品

## 当前验证状态

首版提供参数校验、Playwright 采集适配器、严格筛选与 HTML / Excel 报告。采集适配器正在验证中，当前开发云环境访问 `www.lazada.com.my` 被出口代理拒绝，尚未验证真实商品采集。测试用例使用明确标注的合成网页和商品数据。向用户说明实际状态。

## 执行方式

宿主需要能读取本 Skill、运行 Python 3.10+、执行 Playwright，并访问目标网站。模型使用宿主的额度。脚本内部完成翻页、提取、筛选和报告生成，无逐页或逐商品模型调用。

相对路径均相对于本 Skill 目录。使用现有检出和用户环境，每个云任务已有隔离环境。只有用户明确要求时才创建 Git worktree。

### 1. 整理参数

从用户自然语言提取参数。商品关键词必填，缺失时先询问。明确的数值条件直接采用，未提供的字段应用以下默认值。

```json
{
  "platform": "lazada",
  "site": "MY",
  "keyword": "pleated skirt",
  "min_rating": 4.5,
  "sales_gt": 100,
  "listed_within_months": 6,
  "max_results": 100,
  "min_price": null,
  "max_price": null
}
```

- `keyword` 来自用户需求。为搜索翻译关键词时保持原意，向用户展示实际关键词。示例中的百褶裙只用于说明格式。
- `min_rating` 为商品评分下限，包含边界，范围 0–5。`null` 表示不限。
- `sales_gt` 为销量严格下限，默认必须大于 100。`null` 表示不限。保留网站显示的销量口径，时间段未明确时记为未注明。
- `listed_within_months` 为最近多少个自然月，按马来西亚当天日期计算，包含起始日。用户说不限上架时间时设为 `null`。
- `max_results` 为最多返回商品数量，正整数，允许不足该数量。
- `min_price`、`max_price` 为 MYR 价格边界，默认不限。
- 首版只支持 Lazada / MY。其他平台请求说明当前支持范围。
- 有冲突、模糊价格或缺失关键词时集中询问。其余情况简短复述实际条件和采用的默认值后执行。

将参数写入本次任务目录下的 UTF-8 JSON 文件。使用脚本前先检查 Python、依赖和浏览器状态。

### 2. 准备执行环境

可在用户已有 Python 环境中运行，或创建虚拟环境。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
```

Windows 对应解释器为 `.venv\Scripts\python.exe`。若已有可用 Chromium，可通过 `--browser-path` 指定，省去浏览器下载。依赖安装保留 TLS 与包校验。

### 3. 采集并生成报告

```sh
python3 scripts/run_selection.py --params /absolute/path/params.json --output-dir /absolute/path/outputs
```

常用执行选项如下。

- `--browser-path /path/to/chromium` 使用已有浏览器。
- `--headed` 在有桌面的环境显示浏览器。
- `--profile-dir /absolute/path/.browser-profile` 保留专用浏览器会话。配置目录包含登录状态，留在用户本机。
- `--login` 配合 `--headed --profile-dir`，打开网站后等待用户在浏览器登录，用户回终端按回车再继续。
- `--max-pages 5` 默认最多检查 5 页，`--detail-limit 30` 默认最多补充读取 30 个详情页，`--delay 2` 默认导航间隔 2 秒。达到执行预算时报告会明确显示，用户需要时可调大预算。

遇登录、验证或访问拒绝时保留已取得的结果并报告原因。后续在环境或登录状态变化后重试。

脚本尊重继承的代理与 CA 配置，并显式把代理传给 Playwright。当前云环境需先在环境设置允许 `www.lazada.com.my`。真实页面如果提示其他必需资源域名被阻断，再根据证据补充。

若用户提供已取得的数据，可用 `--input-json /absolute/path/products.json` 验证筛选和报告。输入格式见 `references/data-format.md`，报告始终标记为导入数据。测试数据需要设置 `data_kind: "sample"`，报告会显示测试提示。

### 4. 核查和交付

脚本只向标准输出打印简短 JSON 摘要，包含返回数量、排除原因、采集状态和输出路径。商品明细保存在结果文件中，通常无需将整份明细读入模型上下文。

每次执行创建独立目录，包含 `report.html`、`products.xlsx`、`results.json`。HTML 内嵌同一份真实 XLSX 数据，用户可从页面一键导出。分享 HTML 和 XLSX 的文件链接，说明筛选条件、是否触及预算、访问限制和数据缺失情况。

部分受管理浏览器会限制直接打开本地文件。当前云环境的浏览器测试通过本机 HTTP 服务渲染同一份 HTML，移动端布局、搜索、排序和下载均已检查。需要时可在输出目录运行 `python3 -m http.server 3000 --bind 127.0.0.1` 后通过本机浏览器查看。

严格执行启用的筛选条件。评分、销量、上架时间或价格缺失时计入相应排除原因。页面只有 `100+` 时，无法证明严格大于 100，计入销量边界不确定。上架日期只采纳明确的商品发布日期，评价日期、活动时间和店铺创建时间不能代替。

关键词搜索限定召回范围，首版未做风格、图片语义或商品类目精确识别。数据报告注明该范围，用户可点击原链接复核款式。

退出码 `0` 表示流程正常结束（仍应检查状态和数据量），`2` 表示输入、依赖、浏览器或访问阻塞，`3` 表示采集中途失败并已生成部分报告。零件符合条件时如实交付零结果报告，说明主要排除原因。

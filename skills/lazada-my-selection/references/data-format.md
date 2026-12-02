# 导入商品数据

`--input-json` 接受以下结构。此功能用于处理已取得的商品数据和验证报告流程。商品来源、字段依据和实际采集状态仍需由执行者核查。

```json
{
  "data_kind": "import",
  "products": [
    {
      "id": "平台商品 ID",
      "title": "真实商品标题",
      "url": "实际 Lazada 马来西亚商品链接",
      "image_url": "实际商品图片 HTTPS 链接",
      "price": 39.9,
      "rating": 4.8,
      "sales": {"raw": "231 sold", "value": 231, "kind": "exact", "period": "未注明"},
      "listed_at": "2026-10-12",
      "collected_at": "2026-12-02T15:00:00+08:00",
      "evidence": {
        "rating": "原页面评分字段",
        "sales": "原页面销量字段及其显示口径",
        "listed_at": "原页面明确的商品发布日期字段"
      }
    }
  ]
}
```

商品链接必须为 `lazada.com.my` 或 `www.lazada.com.my` 的 HTTPS 商品详情链接。价格统一为 MYR，缺失字段使用 `null`。`sales.kind` 支持 `exact`、`lower_bound`、`approximate`、`unknown`。销量显示 `100+` 时为 `lower_bound`，值为 100。带 K/M 且没有加号的显示值标为 `approximate`，严格销量条件下无法核验时排除。

标题和关键词的具体匹配由搜索入口决定。脚本校验明确的结构化筛选条件。导入数据需要保留来源依据，测试数据的 `data_kind` 必须为 `sample`，生成的页面与工作簿会标明测试数据。

日期为明确的商品上架日期，格式 `YYYY-MM-DD`。当前采集适配器读取可访问页面的 `pageData.mods.listItems` 与商品 JSON-LD，并从商品卡片回退读取标题、链接和图片。页面结构和字段需通过真实站点验证，上架时间在当前数据源中可能缺失。

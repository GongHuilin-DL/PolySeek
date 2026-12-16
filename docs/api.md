# API 使用示例

> 基础地址：`http://127.0.0.1:8000`

## 资产列表（分页 + 过滤）

```bash
# 第 1 页，每页 10 条
curl "http://127.0.0.1:8000/api/admin/assets?page=1&page_size=10"

# 过滤：只显示视频
curl "http://127.0.0.1:8000/api/admin/assets?media_type=video"

# 过滤：只显示可检索资产
curl "http://127.0.0.1:8000/api/admin/assets?is_searchable=true"

# 过滤：包含"测试"标签
curl "http://127.0.0.1:8000/api/admin/assets?tag=测试"
```

## 策略化删除

```bash
# 软删除（隐藏）
curl -X DELETE "http://127.0.0.1:8000/api/admin/assets/ASSET_ID?policy=soft"

# 删除索引（保留文件）
curl -X DELETE "http://127.0.0.1:8000/api/admin/assets/ASSET_ID?policy=index_only"

# 完全删除（删文件 + 删 DB）
curl -X DELETE "http://127.0.0.1:8000/api/admin/assets/ASSET_ID?policy=index_file"
```

## 标注审核

```bash
# 列出待审核建议
curl "http://127.0.0.1:8000/api/admin/suggestions?status=proposed"

# 批准建议
curl -X POST "http://127.0.0.1:8000/api/admin/suggestions/SUGGESTION_ID/approve?reviewer=admin"

# 拒绝建议
curl -X POST "http://127.0.0.1:8000/api/admin/suggestions/SUGGESTION_ID/reject?reviewer=admin"
```

## 对账报告

```bash
curl "http://127.0.0.1:8000/api/admin/reconcile"
```

## PowerShell 语法

```powershell
# DELETE 请求（软删除）
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/admin/assets/ASSET_ID?policy=soft" -Method DELETE

# DELETE 请求（完全删除）
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/admin/assets/ASSET_ID?policy=index_file" -Method DELETE

# POST 请求（批准建议）
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/admin/suggestions/SUGGESTION_ID/approve?reviewer=admin" -Method POST

# GET 请求（列出资产）
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/admin/assets?page=1&page_size=5" -Method GET
```

## 安装 curl 或使用 HTTPie

### 使用真正的 curl

```powershell
# 用 scoop 安装 curl（推荐）
scoop install curl
```

安装后可使用 Unix 语法：

```bash
curl -X DELETE "http://127.0.0.1:8000/api/admin/assets/ASSET_ID?policy=soft"
```

### 使用 HTTPie

```bash
pip install httpie
```

```bash
# DELETE
http DELETE "http://127.0.0.1:8000/api/admin/assets/ASSET_ID?policy=soft"

# POST
http POST "http://127.0.0.1:8000/api/admin/suggestions/SUGGESTION_ID/approve" reviewer=admin

# GET
http GET "http://127.0.0.1:8000/api/admin/assets" page==1 page_size==5
```

## 身份管理

```powershell
# 列出所有身份
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/admin/persons" -Method GET

# 合并身份
$body = @("person_abc12345", "person_def67890") | ConvertTo-Json
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/admin/persons/merge" -Method POST -Body $body -ContentType "application/json"

# 拆分身份
$body = @("face_123", "face_456") | ConvertTo-Json
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/admin/persons/person_abc12345/split" -Method POST -Body $body -ContentType "application/json"
```
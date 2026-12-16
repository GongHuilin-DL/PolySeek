# Media Search API 契约文档

## 基础信息
- Base URL: `http://127.0.0.1:8000`
- 认证：无（单机部署）
- 响应格式：JSON

## 核心接口

### 1. 搜索 `/api/search`
**POST** `/api/search`

请求体：
```json
json
{
"visual_image": "base64编码的图片",
"semantic_text": "文本描述",
"filters": {
"tags_any": ["标签1", "标签2"],
"tags_all": ["必须包含的标签"],
"media_type": "image|video",
"is_searchable": true,
"has_mosaic": false
},
"top_k": 20,
"per_asset_limit": 1,
"browse": false
}
```


响应：
```json
{
  "items": [
    {
      "asset_id": "uuid",
      "node_id": "node1",
      "media_type": "image|video",
      "file_path": "/path/to/file",
      "title": "标题",
      "description": "描述",
      "tags": ["标签1", "标签2"],
      "score": 0.95,
      "timestamp": 10.5,
      "scene_id": "abc12345",
      "frame_index": 30,
      "matched_segment_count": 3,
      "matched_segments": [
        {"scene_id": "abc12345", "timestamp": 10.0, "frame_count": 4}
      ]
    }
  ],
  "channels": [
    {"channel": "visual", "count": 10},
    {"channel": "text", "count": 5}
  ],
  "filter_sql": "is_searchable = true",
  "browse": false
}
```

### 2. 资产列表 `/api/admin/assets`
**GET** `/api/admin/assets?page=1&page_size=20&media_type=image&is_searchable=true&tag=标签`
响应：
```json
{
  "items": [
    {
      "asset_id": "uuid",
      "node_id": "node1",
      "media_type": "image",
      "file_path": "/path/to/file",
      "title": "标题",
      "description": "描述",
      "is_searchable": true,
      "has_mosaic": false,
      "tags": ["标签1"],
      "created_at": "2024-01-01T00:00:00Z"
    }
  ],
  "total": 100,
  "page": 1,
  "page_size": 20
}
```

### 3. 策略化删除 /api/admin/assets/{asset_id}
**DELETE** /api/admin/assets/{asset_id}?policy=soft|index_only|index_file&operator=admin
响应：
```json
{
  "status": "ok",
  "action": "deleted",
  "asset_id": "uuid"
}
```

### 4. 标注建议列表 /api/admin/suggestions
**GET** /api/admin/suggestions?status=proposed&asset_id=uuid&kind=tag&limit=100
响应：
```json
[
  {
    "suggestion_id": "uuid",
    "asset_id": "uuid",
    "kind": "description|tag",
    "value": "建议内容",
    "source": "ai",
    "status": "proposed|approved|rejected",
    "reviewer": null,
    "created_at": "2024-01-01T00:00:00Z",
    "reviewed_at": null
  }
]
```

### 5. 批准建议 /api/admin/suggestions/{suggestion_id}/approve
**POST** /api/admin/suggestions/{suggestion_id}/approve?reviewer=admin
响应：
```json
{
  "status": "ok",
  "suggestion_id": "uuid",
  "action": "approved"
}
```

### 6. 拒绝建议 /api/admin/suggestions/{suggestion_id}/reject
**POST** /api/admin/suggestions/{suggestion_id}/reject?reviewer=admin
响应：
```json
{
  "status": "ok",
  "suggestion_id": "uuid",
  "action": "rejected"
}
```

### 7. 人脸身份列表 /api/admin/persons
**GET** /api/admin/persons
响应：
```json
[
  {
    "person_id": "person_xxxxxxxx",
    "face_count": 15,
    "face_ids": ["face_id_1", "face_id_2"]
  }
]
```

### 8. 合并身份 /api/admin/persons/merge
**POST** /api/admin/persons/merge
请求体：
```json
["person_abc12345", "person_def67890"]
```

响应：
```json
{
  "status": "ok",
  "merged_person_ids": ["person_abc12345", "person_def67890"],
  "new_person_id": "person_new12345"
}
```

### 9. 对账报告 /api/admin/reconcile
**GET** /api/admin/reconcile
响应：
```json
{
  "db_missing_file": [
    {"asset_id": "uuid", "file_path": "/path/to/missing.jpg"}
  ],
  "fs_orphan": ["/path/to/orphan1.jpg"],
  "islands": [
    {"asset_id": "uuid", "file_path": "/path/to/island.jpg"}
  ],
  "summary": {
    "total_db_assets": 815,
    "total_fs_files": 850,
    "db_missing_file_count": 5,
    "fs_orphan_count": 40,
    "islands_count": 0
  }
}
```

### 健康检查
**GET** /healthz
响应：
```json
{
  "ok": true,
  "node_id": "node1"
}
```
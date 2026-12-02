# 游戏材料图标

`material-icons.webp` 是游戏材料图标的小图集，配套 `material-icons.json` 记录材料 ID、96px 单元格坐标、来源与快照日期。2026-10-27 共包含 61 种材料。渲染时本地加载一次并复用，无需访问素材服务器。

- 原始图集：[企鹅物流物品图集](https://penguin-stats.s3.amazonaws.com/sprite/sprite.202609162042.png)，与[企鹅物流前端 ItemIcon](https://github.com/penguin-statistics/frontend-v2/blob/master/src/components/global/ItemIcon.vue)所用素材相同，原单元格 183px。
- 材料和原始坐标：[企鹅物流 items API](https://penguin-stats.io/PenguinStats/api/v2/items)。仅取 `itemType == MATERIAL` 且有 `spriteCoord` 的项目。
- 图标为《明日方舟》游戏素材，权利归鹰角网络及相关权利方所有。此处仅用于识别查询结果中的游戏材料，不主张素材版权。

更新素材时，应从企鹅物流当前前端确认图集版本，使用同一时间获取的物品坐标裁切，避免图集与坐标错配。按材料 ID 排序后，以八列、96px 单元格生成无损 WebP，并同步更新 JSON 与日期。新增材料应逐一检查图标与名称是否对应，再运行 `tests.test_arknights_farming`。缺失材料只显示“图标缺失”，不得按相近 ID 猜测图标。

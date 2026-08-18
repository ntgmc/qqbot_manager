# 明日方舟截止提醒插件

`arknights_reminders` 为明日方舟国服活动提供主动订阅、截止时间同步和批量群提醒。插件默认关闭，关闭时不会创建数据库、启动后台任务或发起网络请求。

## 数据来源

- PRTS Wiki Semantic MediaWiki API：活动开始、活动结束和兑换结束时间；
- PRTS 活动页与公告 wikitext：寻访、寻访交换所、免费寻访、登录奖励、限时凭证和限时售卖；
- 明日方舟国服官网：发现 PRTS 尚未收录的公告，并为相同截止事项提供第二来源。
- PRTS `卡池一览`：读取常驻标准寻访的 `shop=1` 和常驻中坚寻访的 `shop2=1` 六星干员，在高级凭证区 180 黄票事项中显示具体干员。

相同事项的两个来源在 60 秒内一致时合并。明确的 PRTS 语义字段或完整公告时间区间可以直接发布；来源冲突、抓取事件被超管锁定后发生变化等情况进入待审候选。两个来源相互独立，一个来源失败不会阻止另一个来源刷新。

## 配置

```dotenv
ARKNIGHTS_REMINDERS_ENABLED=true
ARKNIGHTS_REMINDER_GROUP_IDS=[123456789]
ARKNIGHTS_REMINDER_DATABASE_PATH=data/arknights_reminders.sqlite3
ARKNIGHTS_PRTS_API_URL=https://prts.wiki/api.php
ARKNIGHTS_OFFICIAL_NEWS_URL=https://ak.hypergryph.com/news
ARKNIGHTS_REMINDER_REFRESH_INTERVAL_MINUTES=30
ARKNIGHTS_REMINDER_DISPATCH_INTERVAL_SECONDS=60
ARKNIGHTS_REMINDER_REQUEST_TIMEOUT_SECONDS=15
ARKNIGHTS_REMINDER_REQUEST_RETRIES=3
ARKNIGHTS_REMINDER_MAX_MENTIONS_PER_MESSAGE=50
ARKNIGHTS_REMINDER_CATCHUP_GRACE_MINUTES=360
```

目标群必须是 `MANAGED_GROUP_IDS` 的子集。所有日期按 `TIMEZONE` 解释，默认 `Asia/Shanghai`。

## 成员命令

群内命令必须提及 Bot 或回复 Bot。

```text
@Bot 提醒 列表 [分类] [页码]
@Bot 提醒 分类
@Bot 提醒 订阅 <分类> [7天 3天 1天 12小时 3小时 1小时]
@Bot 提醒 取消订阅 <分类>
@Bot 提醒 我的
@Bot 帮助 提醒
```

档位支持填写一个或多个，例如 `提醒 订阅 活动商店 3天 1天`；省略档位时使用 `3天/1天/12小时`。订阅以分类为单位持续生效，自动覆盖以后出现的同类事项，直到成员执行 `提醒 取消订阅 <分类>`。升级时已有的单事项订阅会合并到对应分类，档位取并集；旧的单事项忽略设置会被清除。

## 管理命令

主人和有效超管可在专用管理群或好友私聊中执行：

```text
提醒管理 候选 [页码|ID]
提醒管理 发布|驳回 <候选ID>
提醒管理 新建 <模板> <YYYY-MM-DD HH:MM> <全部|群号|别名> | <标题> | <内容>
提醒管理 修改 <ID> <截止|标题|内容|分类|范围> <值>
提醒管理 暂停|恢复|删除|同步源 <ID>
提醒管理 刷新 [全部|PRTS|官网]
提醒管理 状态
提醒管理 确认
```

删除和提前截止需要在 120 秒内二次确认。修改抓取事项后该事项会锁定，后续来源变化进入候选；`同步源` 清除锁定并重新应用最新来源。

## 投递规则

- 按群、事项和提前量合并订阅者，一条消息批量 mention；
- 单条消息默认最多 mention 50 人，超过后按最少消息数分块；
- 发送前过滤已经退群的账号；
- 失败按照 1、5、15、30 分钟重试，不跨越截止时间；
- 停机恢复只补发六小时内最近一次错过的档位；
- 周常在每周一 04:00 重置，提醒每周任务、每周剿灭和周期限理智药剂；
- 月常在每月 1 日 04:00 重置，提醒绿票商店、黄票商店和保全派驻；
- 高级凭证区 180 黄票六星干员合同分别随标准寻访和中坚寻访每 14 天轮换；两套刷新时间独立，具体干员公布后自动更新事项标题和正文；
- Bot 无法读取个人背包，药剂提醒仅提示检查可能过期的物品。

## 验证

```bash
uv run python -m unittest -v tests.test_arknights_reminders
git diff --check
```

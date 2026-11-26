# 同传接线规划与试音服务

会议试音时, 音控录入**原声语种、现有接线、要锁定的监听源**, 服务算出**每个译席应接哪一路信号**、哪些语种**停供**, 可以直接照着接线。
接好线后可在同一服务里**开始试音**: 提交带线号的完整实接表, 逐席领单回报, 只有本席与沿途上游都通过的语种才列入**可交付清单**。

> 试音状态保存在**进程内存**, 服务必须**单进程单实例**运行(镜像里固定 `--workers 1`, 不要水平扩容)。重启即丢失本场试音状态。

## 接线规则

- 最多录入 **16 个译席**; 各席**输出语种互异**, 并自报能听懂哪些语种;
- 每个供声席**只接一路**自己听得懂的信号; 同一路信号**可供多席**监听;
- 从原声数起, 每路译声**最多经过两席(含发声席)**: 直取原声为一级, 听一级译声为二级, 二级译声不再供别人听;
- **锁定**监听源的译席必须照接并供声; 锁定之间无法同时满足时, **只报冲突**(HTTP 409), 不出方案;
- 优化目标: 先让**供声语种数最多**, 再让**要拆掉的原接线最少**(并列时少改动、少接力)。

## 试音规则

- 本场的**原声与译席阵容固定**(在 `/soundcheck/start` 一次提交); 开始试音和每次换线都提交**完整实接表**, 表里没列出的译席即视为未接线;
- 实际接线的格式沿用 `/plan` 的译席 + 信号语种, 每条**另记线号** `wire_id`(线号全场唯一, 每席至多一条);
- 实接表必须符合既有的监听语种与两级接力规则: 每条接线的监听语种须是该席听得懂的语种, 且从原声到该席最多两席; 不成立时**整次提交被拒(409), 原线路和试音状态原样保留**;
- 已接线的译席领一张**试音单**, 凭单回报 `passed: true/false`;
- 从原声到该席的**任一段**接线若拆除、换源或换线号, 该席需重测: 旧单**立即作废**, 即使把原线插回去也一样(作废是事件性的, 不复活), 同时发新单; 受影响的还有所有**沿途下游**译席; 其余译席的单据与结果照用;
- 查询列出每席状态: **未接线 / 待测 / 通过 / 失败**;
- 只有**本席和沿途上游译席都已通过**, 该席输出语种才进入 `deliverable_languages`;
- 上游改判失败时, 下游语种**立即从可交付清单撤下**, 但下游的通过记录保留; 上游复测通过后, 下游**直接恢复交付**, 无需重测。

## 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000 , 健康检查 GET /health , 交互文档 /docs
```

> 不需要持久化数据; 试音状态在内存里, 容器重启后需重新 `/soundcheck/start`。Compose 里只有一个服务, 不要加 `--scale`。

本地开发(不用 Docker):

```bash
pip install -r requirements.txt -r requirements-dev.txt
uvicorn app.main:app --reload
pytest                 # 跑接线规与试音情形的测试
```

## API

### `POST /plan`

请求体:

| 字段 | 说明 |
|---|---|
| `floor_language` | 原声语种 |
| `booths[]` | 译席: `id`、`output_language`(互异)、`understands[]`(能听懂的语种) |
| `existing[]` | 现有接线: `booth` + `source`(现接信号语种, 每席至多一条) |
| `locks[]` | 要锁定的监听源: `booth` + `source`(每席至多一条) |

`source` 用**语种**标识信号: 等于原声语种 = 接原声; 等于某席输出语种 = 接该席输出。

响应(200):

| 字段 | 说明 |
|---|---|
| `assignments[]` | 每席应接的信号: `source_kind`(`floor`/`booth`/`none`)、`source_language`、`source_booth`、`depth`(1=直取原声, 2=听一级译声, 0=未接)、`kept_existing` |
| `supplied_languages` | 供声语种(已最多) |
| `unsupplied_languages` | **停供语种**: 方案中未供声的译席输出语种 |
| `kept_connections` / `removed_connections` | 保留的 / **要拆掉的原接线**(已最少) |
| `summary` | 计数汇总 |

冲突(409): 只报冲突, 不出方案 —— `detail.conflicts[]` 列出每处冲突的译席、锁定源和原因
(听不懂锁定源 / 锁定源不存在 / 源席只能处二级、再供就超两席 / 源席自身被锁成二级 / 不能监听自己输出)。

录入不合法(422): 译席编号或输出语种重复、超过 16 席、输出语种等于原声、接线指向未录入的译席、同一席多条接线。

## 可试用的请求

启动服务后直接执行(`examples/` 目录已附请求体):

```bash
# 1) 基本方案: A 直取原声出英语, B 听 A 出法语; D 只听得懂法语(二级信号) -> 韩语停供
curl -s -X POST http://localhost:8000/plan -H 'Content-Type: application/json' \
  -d @examples/01_basic.json | python3 -m json.tool

# 2) 锁定照接: B 被锁定听 A 的英语, 必须照接并供声
curl -s -X POST http://localhost:8000/plan -H 'Content-Type: application/json' \
  -d @examples/02_locked.json | python3 -m json.tool

# 3) 锁定冲突: D 被锁定听 B 的法语, 但 B 听不懂原声、法语必是二级译声 -> 409 只报冲突
curl -s -X POST http://localhost:8000/plan -H 'Content-Type: application/json' \
  -d @examples/03_conflict.json | python3 -m json.tool
```

手写一个:

```bash
curl -s -X POST http://localhost:8000/plan -H 'Content-Type: application/json' -d '{
  "floor_language": "ja",
  "booths": [
    {"id": "A", "output_language": "en", "understands": ["ja"]},
    {"id": "B", "output_language": "fr", "understands": ["ja", "en"]},
    {"id": "C", "output_language": "de", "understands": ["ja"]}
  ],
  "existing": [{"booth": "B", "source": "en"}],
  "locks": []
}'
# B 听得懂原声、原接线是听 A: 没有别人依赖法语时, B 会降到二级保住原接线(拆 0 条)
```

## 试音 API

所有接口返回 JSON; 试音相关的操作在没有进行中的试音时返回 409(`detail.code = no_active_session`)。

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/soundcheck/start` | 开始试音: `floor_language`、`booths[]`(同 `/plan`)、`connections[]`(完整实接表) |
| `POST` | `/soundcheck/swap` | 换线: `connections[]` 为换线后的完整实接表; 未列出即拆线 |
| `GET` | `/soundcheck/status` | 各席状态、每条接线的深度与上游链、可交付/不可交付语种 |
| `GET` | `/soundcheck/tickets/{ticket_id}` | 单张试音单详情(路径、是否作废、被哪张单替换) |
| `POST` | `/soundcheck/tickets/{ticket_id}/result` | 凭单回报: `{"ticket_id": "...", "passed": true}` 或 `{"result": "pass"}` |
| `POST` | `/soundcheck/end` | 结束本场试音并清空状态 |
| `DELETE` | `/soundcheck` | 仅清空状态(复位/测试用, 204) |

实接线 `connections[]` 的元素:

| 字段 | 说明 |
|---|---|
| `booth` | 译席编号 |
| `source` | 监听信号语种(原声语种 = 接原声, 某席输出语种 = 接该席) |
| `wire_id` | **线号**, 本场唯一, 用来识别"这段线有没有换过" |

实接表校验(不通过则整次提交 409, 且不改动任何状态), `detail.violations[]` 逐条给出 `booth` / `code` / `message`:

| code | 含义 |
|---|---|
| `unknown_booth` | 实接线指向未录入的译席(换线时) |
| `cannot_understand_floor` | 该席听不懂原声, 不能接原声 |
| `cannot_understand_source` | 该席听不懂所监听的语种 |
| `cannot_monitor_own_output` | 监听自己的输出 |
| `source_not_found` | 监听语种既不是原声, 也没有译席输出 |
| `relay_source_not_wired` | 监听的上游译席自己没有接线 |
| `relay_depth_exceeded` | 上游已处二级, 再供就超过两席 |
| `relay_cycle` | 接线形成环路, 回溯不到原声 |
| `relay_source_invalid` | 上游接线本身不成立 |

录入不合法(422): 同一席出现多条实接线、线号重复; 开始试音时实接线指向未录入的译席。换线时译席阵容已固定、请求模型看不到名单, 同一问题改由实接校验报 `unknown_booth`(409)。

响应要点:

| 字段 | 说明 |
|---|---|
| `booths[]` | 每席: `state`(`not_wired`/`pending`/`passed`/`failed`)、`state_label`(未接线/待测/通过/失败)、`connection`(含 `wire_id`、`depth`)、`ticket_id`、`upstream[]`、`deliverable`、`blocked_reason` |
| `deliverable_languages` | 本席与沿途上游都已通过的输出语种(可交付清单) |
| `withheld_languages[]` | 未进入可交付清单的语种及原因(`not_wired`/`ticket_pending`/`ticket_failed`/`upstream_not_passed`) |
| `issued_tickets[]` / `voided_tickets[]` | 本次提交新发 / 作废的试音单 |
| `retained_booths` / `invalidated_booths` / `newly_wired_booths` / `unwired_booths` | 换线影响的译席分类 |
| `withdrawn_languages` / `restored_languages` | 本次操作导致撤下 / 恢复交付的语种 |
| `summary` | 计数汇总 |

错误码: 无进行中试音 409 `no_active_session`; 已有试音再开始 409 `session_already_active`; 实接被拒 409 `wiring_rejected`; 旧单/作废单回报 409 `ticket_voided`; 单号不存在 404 `ticket_not_found`; 路径与请求体单号不一致 422 `ticket_id_mismatch`。

## 试音演示(可直接执行)

```bash
# 1) 开始试音: A 直取原声出英语; B 听 A 的英语出法语; C 直取原声出德语
curl -s -X POST http://localhost:8000/soundcheck/start -H 'Content-Type: application/json' \
  -d @examples/soundcheck_start.json | python3 -m json.tool
# 每个已接线译席拿到一张试音单(SC-0001 A / SC-0002 C / SC-0003 B), 状态均为"待测"

# 2) 逐席回报(单号以实际返回为准; ticket_id 可省略, 也可写在请求体里做二次核对)
curl -s -X POST http://localhost:8000/soundcheck/tickets/SC-0003/result \
  -H 'Content-Type: application/json' -d '{"passed":true}'
# 此时 B(听 A)已通过, 但 A 未通过 -> fr 仍不可交付(blocked_reason = upstream_not_passed)
curl -s http://localhost:8000/soundcheck/status | python3 -m json.tool
curl -s -X POST http://localhost:8000/soundcheck/tickets/SC-0001/result \
  -H 'Content-Type: application/json' -d '{"ticket_id":"SC-0001","result":"pass"}'
# A 通过后 en、fr 都可交付; C 仍是待测

# 3) 查询各席状态(未接线/待测/通过/失败)与可交付清单
curl -s http://localhost:8000/soundcheck/status | python3 -m json.tool

# 4) 换线: B 改听 C 的德语; C 换线号 -> B、C 的旧单作废并重发新单, A 的单据与结果照用
curl -s -X POST http://localhost:8000/soundcheck/swap -H 'Content-Type: application/json' \
  -d @examples/soundcheck_swap.json | python3 -m json.tool
# 返回 invalidated_booths=["B","C"], retained_booths=["A"], withdrawn_languages=["fr"]

# 5) 不合格换线(C 听不懂 fr): 409, 原线路与试音状态不变
curl -s -X POST http://localhost:8000/soundcheck/swap -H 'Content-Type: application/json' \
  -d @examples/soundcheck_swap_invalid.json | python3 -m json.tool
# 再查询一次, 各席状态与换线前逐字段相同

# 6) 用已作废的旧单回报 -> 409 ticket_voided
curl -s -X POST http://localhost:8000/soundcheck/tickets/SC-0002/result \
  -H 'Content-Type: application/json' -d @examples/soundcheck_result_voided.json | python3 -m json.tool

# 7) 换回原线: B、C 仍要重测(旧单不复活), 需用新发的单重新回报
curl -s -X POST http://localhost:8000/soundcheck/swap -H 'Content-Type: application/json' \
  -d '{"connections":[
    {"booth":"A","source":"ja","wire_id":"W-01"},
    {"booth":"B","source":"en","wire_id":"W-02"},
    {"booth":"C","source":"ja","wire_id":"W-03"}]}' | python3 -m json.tool

# 8) 结束本场
curl -s -X POST http://localhost:8000/soundcheck/end
```

## 目录结构

```
app/main.py         FastAPI 入口(/plan、/soundcheck/*、/health)
app/models.py       录入模型与校验(16 席上限、输出语种互异、实接表/试音单校验)
app/solver.py       求解器: 供声最多 -> 拆线最少(枚举降级组合取最优)
app/soundcheck.py   单进程试音状态机: 实接校验、发单/作废、可交付清单、上下游联动
tests/              关键接线与试音情形的单元测试与 API 测试
examples/           可直接 POST 的示例请求体
Dockerfile / docker-compose.yml
```

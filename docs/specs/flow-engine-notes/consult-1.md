# 相談 1：工程の定義とエンジンを分ける作り替え（別のモデルへの批評の依頼）

あなたは、このリポジトリ（Atelier というコーディング用のスキル）の設計の批評役です。ファイルは読むだけにし、何も書き換えないでください。答えは日本語で、番号を付けて、短く書いてください。賛成するところより、反対・見落とし・危ないところを優先してください。

## 読むもの

- `docs/specs/flow-engine-notes/grill-round-1.md`：持ち主と決めたこと（10 問）と、今の形の事実
- `docs/specs/flow-engine-notes/grill-round-2.md`：次に聞く予定の問いの下書き（Q11〜Q20。まだ決まっていない）
- `docs/specs/flow-engine-notes/statechart/AtelierFlow.tla`：下の「整理案」の TLA+ のモデル。`statechart/tla-rs.txt` と `statechart/report.md` が検査の結果（464 の状態で 12 の規則が通った）、`statechart/chart.mmd` が図
- 今のコード：`skills/atelier/atelier/flow.py`（遷移表と never の規則）、`skills/atelier/atelier/actions.py` の `ensure_pending_action`（3053 行目から）、`skills/atelier/conductor.py` の `_handle_launch_done`（1197 行目）・`_handle_check_done`（645 行目）・`_cmd_answer`（2190 行目）・`_cmd_drive`（2585 行目）
- 前提の仕様：`docs/specs/atelier-v8.md`、`docs/specs/acceptance-first-tests.md`

## 狙い

工程（状態・遷移・関門・役・never の規則）を、Python への直書きから、編集できるフロー定義（JSON）に移す。工程の名前を知らないエンジンがフロー定義をたどる。ユーザーは流れを編集でき、保存のたびに検査器が never の規則を確かめる。振る舞いは変えない（今の結合テストが通ること）。

持ち主は、さらに「モジュールを細かく分け、`conductor.py`（2,720 行）という巨大な塊を無くす」ことを望んでいる。

## 整理案 1：29 の状態を 17 の工程にまとめる

工程の中の繰り返しは、工程の型の中に閉じる（1 巡目の Q5）。そうすると、今の状態は次のようにまとまる。

| 工程（案） | 今の状態 | まとめる理由 |
|---|---|---|
| 調べる | `surveying`・`asking_omm`・`scanning_omm` | OMM の問いとスキャンは、調べる工程の中の前段 |
| 詰めるかを聞く | `asking_interview` | |
| 詰める | `interviewing`（巡は中に閉じる） | |
| 仕様の承認 | `awaiting_spec_approval` | |
| 計画する | `planning` | |
| 計画の承認 | `awaiting_plan_approval` | |
| データを用意する | `preparing_data` | |
| 受け入れテストを作って鍵をかける | `building_acceptance`・`checking_red`・`reviewing_acceptance` | 3 つは互いに戻り合い、出口は「鍵をかけた」だけ |
| wave ごとに作って確かめる | `building`・`checking`・`asking_plan_return` | wave の繰り返しと持ち越し。途中の戻りの問いは工程の中の問いにし、「計画を直す」と答えたら計画へ出る |
| 最後の見直し | `reviewing` | |
| E2E を流す | `running_e2e` | |
| Mutation を当てる | `running_mutation` | |
| 振り返る | `triaging` | |
| 直す一覧の承認 | `awaiting_fix_approval` | |
| 直す | `fixing`（修正のグループと鍵を外す確かめは中に閉じる） | |
| 最後の検査 | `final_checking` | |
| 報告する | `reporting`・`done` | |

横断の 5 つの問い（予算・計画が崩れた・sensitive・テンプレートの切り替え・守りの規則）は、エンジンの割り込み 1 つにする。

これに合わせて、エンジンの規則「決める役に途中で戻るのは問いの後だけ」を、「問いの工程から」ではなく「ユーザーの答えから出た結果のときだけ」と言い換える（工程の中の問いの答えでも出られるように）。

整理すると、run の記録の `state` の値が変わる。テストは状態の名前を約 40 か所で直に設定しているので、そこを書き換えることになる。保存済みの run は、古い状態の名前から「新しい工程と、その中の段」への対応表で読む。

## 整理案 2：Conductor を無くすモジュールの分け方

```
skills/atelier/
  conductor.py          薄い CLI（引数を読んでエンジンを呼ぶだけ。150 行ほど）
  flows/default.json    既定のフロー定義
  atelier/
    engine/
      engine.py         フロー定義をたどる。型の act / take を呼び、結果の名前を行き先に直し、
                        承認・入った回数・割り込み・規則の検査・履歴を受け持つ
      flowdef.py        フロー定義の読み込みとスキーマの検査
      check.py          保存のときの検査器（行き止まり・行き先の無い結果・届かない工程・
                        入れるものの無い道筋・never の規則）
      show.py           Mermaid の図を書き出す
      conditions.py     行き先を分ける条件の一覧（needs_data・acceptance_pending・mutation_due など）
    stages/             工程の型。1 ファイル 1 型（17 個）。宣言・act・take だけを持つ
    launch/             どの起動にも共通のもの：依頼文を組む、起動の前の G3・G4・G11、
                        起動の後の G1・G2、一斉起動、使用量の記録
    drive.py            モデルの要らない手を回す（今の _cmd_drive・_run_check・_run_batch）
    （部品は今のまま）  locks・retro・backlog・hidden・mutation・acceptance・interview・survey・
                        plan・pages・record・guards・runners・template・state
```

`actions.py`（3,236 行）と `conductor.py` の大きな本体は、`stages/`・`launch/`・`drive.py` に分かれて無くなる。

移す順（どの段でもテストが通るように）：

1. エンジン・フロー定義の読み込み・検査器・図を作る。既定のフロー定義は、まず今の 24 の状態をそのまま写す。今の状態ごとの処理は、状態の名前から関数を引く表（登録表）に置き換え、エンジンがその表を呼ぶ。`flow.py` の遷移表は消す。
2. 状態ごとの処理を、1 つずつ `stages/` のモジュールに移す。登録表の 1 行を差し替えるだけなので、別の PBI と同時に進められる。
3. 状態を 17 の工程にまとめる（整理案 1）。テストの状態の名前と、保存済みの run の対応表をここで直す。
4. `launch/` と `drive.py` を切り出し、`conductor.py` を薄い CLI にする。
5. `start --flow`、run のフロー定義の写し、`flow check`・`flow show` の CLI、文書と用語集。

## 聞きたいこと

1. 整理案 1 のまとめ方は妥当か。まとめすぎ（フロー定義で編集したくなる境目を工程の中に隠している）や、まとめ足りないところはあるか。特に「受け入れテストを作って鍵をかける」と「wave ごとに作って確かめる」を 1 つずつにしてよいか。
2. 工程の型の契約（`act`：次の 1 手か結果の名前を返す、`take`：返ってきたものを受け取って結果の名前か「続ける」を返す、と 4 つの宣言）に穴はあるか。今の「次の 1 手は何度呼んでも同じ状態から同じ答えを返す」（冪等）を守れるか。
3. never の規則の 2 層（エンジンの規則は型の宣言と承認の名前で書き、消せない。フローの規則は `max_entries`・`not_after`・`only_when` の 3 種類でフロー定義に書く）で、ユーザーの編集が危ない流れを作れてしまう穴はあるか。具体的な編集の例で示してほしい。
4. 整理案 2 の分け方と移す順に、危ないところはあるか。もっと細かく分けるべきところ、逆に分けすぎのところはあるか。`conductor.py` を薄い CLI として残す代わりに、名前ごと無くすべきか。
5. 保存のときの検査器を、Python で同梱する（1 巡目の Q7）のと、Rust の TLA+ 検査器（tla-rs、1 つの実行ファイル）を任意で使うのと、どちらがよいか。フロー定義から TLA+ を書き出して tla-rs に渡す形は、保守に見合うか。
6. ほかに、この作り替えで見落としていることがあれば挙げてほしい。

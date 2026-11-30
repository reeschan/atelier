# 相談 1 への答え（Gemini 4 Neon、agy の plan モード、2026-11-29）

相談の資料は `consult-1.md`。答えは手を入れずに写した（リンクだけ相対パスに直した）。コードの事実に当たる指摘（G7 の判定、`retro.write` の書き直し、承認ページの工程の文字、一斉起動の受け取り）は、Claude が読んで確かめた。

---

[consult-1.md](../../../docs/specs/flow-engine-notes/consult-1.md) と関連文書・実装を読んだうえでの批評です。反対・見落とし・危ない点を優先し、6 問に沿って短く挙げます。

---

### 1. 整理案 1（29 状態 → 17 工程）の妥当性

- **既存合意との衝突**: [grill-round-1.md](../../../docs/specs/flow-engine-notes/grill-round-1.md)（Q2：結合テストを変えずに通す）および [grill-round-2.md](../../../docs/specs/flow-engine-notes/grill-round-2.md)（Q16・Q19：今の状態名と 1 対 1 を維持）と正面から矛盾します。図をすっきり見せたいだけなら、ランタイムの `state` を潰さず `flow show` 側のグループ折りたたみに留めるべきです。
- **「受け入れテストを作って鍵をかける」はまとめすぎ**:
  - 実装役（`building_acceptance`）・機械検査（`checking_red`）・**決める役（`reviewing_acceptance`）**・ロック（現在 `building` 入口の [actions.py](../../../skills/atelier/atelier/actions.py#L3110-L3112)）が 1 工程に混ざります。
  - 1 つの型が「リポジトリを書く」かつ「決める役を呼ぶ」ため、エンジンの規則の前提となる型の性質宣言が壊れます。[AtelierFlow.tla](../../../docs/specs/flow-engine-notes/statechart/AtelierFlow.tla#L122) でも `acceptance` 内の planner 起動は `ReturnWithoutAsking` の監視外に落ちています。
  - 「Red の確認だけ残して planner の確認を省く」「鍵をかける前に承認を挟む」といった自然な編集もできなくなります。
- **「wave ごとに作って確かめる」はまとめすぎ**:
  - 実装・wave 検査・控え検査（`hidden_check`）・`asking_plan_return` の 4 段を 1 型に閉じ込めると、`stages/waves.py` がミニ `conductor.py` 化します。
  - 割り込み（budget / guard 等）から復帰するとき、`return_state="waves"` だけでは内部のどの段（build / check / hidden / ask）にいたかの復元責務が型側に漏れ出ます。
  - `asking_plan_return` を中に入れたせいで `ReturnWithoutAsking` を「問いの工程から」→「ユーザーの答えから」に緩める羽目になっており、これが後述（3 番）の抜け道を生みます。
- **その他の見落とし**:
  - `reporting` と `done` を 1 つにすると、[conductor.py](../../../skills/atelier/conductor.py#L309) の G7（`state != "done"` で未完了 run 上書き防止）が崩れます。実際 [AtelierFlow.tla](../../../docs/specs/flow-engine-notes/statechart/AtelierFlow.tla#L16) でも `"report"` と `"end"` に分けており、`done` は終端状態として独立させるべきです。
  - `surveying` + `asking_omm` + `scanning_omm` も「モデル起動・ユーザー質問・呼び出し側作業」の 3 種が 1 工程に混ざり、型の契約を濁らせます。

---

### 2. 工程の型の契約（`act` / `take` / 4 宣言）と冪等性

- **`act` 自体は冪等ではない（現状はキャッシュ依存）**:
  - 今の冪等性は `ensure_pending_action` 冒頭の `if run.get("pending_action") is not None: return ...` に頼っているだけです。実体は `next_launch_id`、`pbi["status"] = "building"`、`locks.lock()`（git commit + 外部ハッシュ書込）、`snapshot_fix_tree()`、`make_unlock_check()`（一時 `git worktree` 作成、[actions.py](../../../skills/atelier/atelier/actions.py#L763)）、`make_hidden_check()`（鍵フォルダへのファイル書き出し）、プロンプトファイル生成と強い副作用だらけです。
  - `act` が outcome を返して即遷移する連鎖（例：E2E スキップ → Mutation スキップ → `_skip_empty_triage`）の途中で例外が出ると、途中の副作用だけ残り冪等性が壊れます。冪等性を保つなら「`act` は外部 I/O や `launch_seq` 更新をしない設計」にするか、少なくともエンジンが `pending_action` 単位で再入させない契約を明記すべきです。
- **契約に欠けている 4 つの口**:
  1. **事前検証（`validate`）**: 現状は [conductor.py](../../../skills/atelier/conductor.py#L1065-L1150) で usage 記録・`completed_launches` 追記の前に結果 JSON を検証し、不正なら `pending_action` を残して拒否します。これを `take` に混ぜると、状態変更途中の例外や usage 二重記録が起きます。副作用なしの `validate` を分けるべきです。
  2. **起動属性の宣言（G1 境界）**: `allowed_paths_for`・`outside_edit_rule`・`opened_files`・`level`・`_step_for_launch` が [actions.py](../../../skills/atelier/atelier/actions.py#L1052-L1109) や [conductor.py](../../../skills/atelier/conductor.py#L241-L277) で `run["state"] == "fixing"` 等を直見しています。これを `act` の戻り値（起動仕様）に載せないと、`launch/` が工程名を知ることになります。
  3. **一斉起動（`launches` バッチ）の受け取り**: [_finish_batch](../../../skills/atelier/conductor.py#L1858-L1877) は `accepted` メンバーごとに `_handle_launch_done` を複数回回したあとで `bad` や `stopped` を処理します。1 件目の `take` が outcome を返して遷移してしまうと 2 件目が別工程で走るため、バッチ対応の契約が抜けています。
  4. **`act` 中の割り込み**: 現状 `_launch_for_state` や `_check_action` が内部から `flow.apply_event(run, "guard_violation" / "budget_exceeded")` を直接呼んで再帰します（[actions.py](../../../skills/atelier/atelier/actions.py#L1859), [L2870](../../../skills/atelier/atelier/actions.py#L2870)）。型が割り込み遷移を直接起こせないよう、「型は起動要求を返し、エンジン（`launch/`）が G3/G4/G11/予算を検査して割り込みに落とす」形にすべきです。

---

### 3. never の規則の 2 層で危ない流れを作れる穴（具体例）

1. **承認の付与をフロー定義に書ける穴（Q13）**:
   - 編集例：`surveying` の `survey_done` に `"approves": ["spec", "plan"]` を付け、承認工程を削除する。
   - 結果：`specOk`・`planOk` が真になるため `PlanWithoutSpec`・`BuildWithoutPlan` を素通りし、無承認実装が可能になります。**どの承認を付けられるかはフロー定義ではなく承認型のコード宣言に固定すべき**です。
2. **`byAnswer` への言い換えによる `ReturnWithoutAsking` の抜け道**:
   - 編集例：`awaiting_fix_approval` の `nothing_to_fix` の行き先を `planning` に変える。`specOk` も `byAnswer` も真なのでエンジン規則を通過し、見直し・E2E 後に再計画へ戻れます。
   - さらに [AtelierFlow.tla](../../../docs/specs/flow-engine-notes/statechart/AtelierFlow.tla#L97) では割り込み復帰（`Resume`）も `byAnswer' = TRUE` にしており、通常の質問回答と割り込み復帰の区別が曖昧です。
3. **フロー規則を消すことで無限課金ループ・前提違反が通る穴**:
   - 編集例①：`max_entries` を消し、`review → e2e → triage → fix_approval → fix → review` のループを作る。`fix_approval → nothing_to_fix → report` が残っていれば「どの工程からも報告に届く」を満たすため検査を通り、予算上限まで無限に回ります。
   - 編集例②：`only_when: acceptance_first` を消して `plan_approval → acceptance` を無条件に繋ぐと、テストランナーの無いリポジトリで実行時失敗します。`AcceptanceWithoutToggle` は「型の前提条件」であり、ユーザーが消せる層に置くべきではありません。
4. **`BuildBeforeData`・`BuildBeforeLock` が保存時検査から抜ける穴**:
   - 編集例：`preparing_data` や `acceptance` をフロー定義から消し、`plan_approval` の `approve` を無条件で `waves` に繋ぐ。
   - 結果：Q6 でこれらを「型と部品の中」に残すと、保存時の検査を通り実行時に `InvariantError` で落ちます。`Q15`（入れるもの・出すもの）でも「データ要／受け入れ優先のときだけ必須」という条件付き必須入力は表せず、任意入力にすればすり抜けます。（[AtelierFlow.tla](../../../docs/specs/flow-engine-notes/statechart/AtelierFlow.tla#L123) には `BuildBeforeData` があるのに Q6 と食い違っています。）
5. **並び替えによる暗黙の上書き破壊（静的 I/O 検査で見抜けない穴）**:
   - 編集例：Q2 で将来例に挙がっている「`e2e` のあとに `reviewing` を置く」。
   - 結果：今の `reviewing` は `retro.write(root, run, kept, dropped)` で振り返り一覧を上書きする（[conductor.py](../../../skills/atelier/conductor.py#L1327)）ため、先に `e2e` や `mutation` が書いた失敗・生き残りが消えます。
6. **replan 後の成果物失効を Q15 が見抜けない穴**:
   - 編集例：`replan` で `planning` に戻った後、2 回目の `plan_done` を `plan_approval` や `preparing_data` を通さず別経路に流す。単純な「過去に 1 回出たか」の集合検査では、`replan` で無効化される成果物（データ・鍵・計画）の不足を見逃します。

---

### 4. 整理案 2 の分け方・移す順・`conductor.py` の扱い

- **移す順が危ない（2 点）**:
  1. **ステップ 4（`launch/`・`drive.py` 切り出し）が遅すぎる**: 今の状態処理は `launch/`（プロンプト生成・G3/G4/G11・G1/G2・一斉起動・使用量記録）と強結合しています。ステップ 1〜2 で `stages/` を先に切り出すと、全ステージが旧 `actions.py`・`conductor.py` に循環参照します。**`launch/` と `drive.py` の抽出をステップ 1〜2 より先にやるべき**です。
  2. **ステップ 2 → 3 が二重作業**: 24 状態の型を作ってからすぐ 17 工程へ統廃合＋テスト書き換えをするのは手戻りが大きすぎます。整理案 1 を採るか Q16/Q19（24 状態維持）を採るか先に決め、1 回で移すべきです。
- **分けすぎ／分け足りなさ**:
  - **分けすぎ**: `stages/` に 1 ファイル 1 型で 17〜24 個置くと、30 行の極小ファイルと数百行の巨大ファイルが混在します。`intake` / `plan` / `acceptance` / `build` / `finalize` / `fix` のように 5〜6 モジュールにまとめる方が見通しと共通処理の置き場が良いです。
  - **分け足りなさ（行き場のない塊）**: [actions.py](../../../skills/atelier/atelier/actions.py)（3,236 行）の大半を占める **報告・handoff 生成**、**承認ページの presentation 組み立て**、**プロンプト組み立て** の置き場が整理案 2 から抜けています。これを `report.py`・`present.py`・`prompts.py` 等に明示的に分けないと、`launch/` や `stages/` が再び肥大化します。また、5 種の割り込みの質問生成・回答処理も約 150 行超あるため `engine/interrupts.py` に分けるべきです。
- **`conductor.py` は残すべきか**:
  - **名前を残して薄い CLI にすべき**です。[SKILL.md](../../../skills/atelier/SKILL.md#L10-L36) の外部コマンド契約であり、Seam 1 テストも直接呼んでおり、Q3 の合意とも一致します。名前を消すメリットはありません。

---

### 5. Python 同梱検査器 vs `tla-rs` 任意併用

- **Python 同梱検査器の一本化を推奨。フロー定義 → TLA+ 生成 → `tla-rs` は保守に見合いません。**
- 理由：
  - 「任意」にした時点で Python 検査器が必須になり、意味論を 2 か所で二重保守することになります（両者のズレが一番危ない）。
  - 状態空間は数百〜数千規模で、Python の素直な BFS で数十 ms で終わります。
  - ユーザー向けの日本語反例（工程ラベル・結果名・破れた規則）は、Python BFS の親ポインタから直接組む方が圧倒的に単純で質が高いです。TLA+ 経由だと ASCII 変換と出力の逆パースが必要になります。
  - クロスプラットフォームのバイナリ配布や `tla-rs` 独自の方言・制約を抱えるコストに見合いません。TLA+ は「設計時の検証」や「Python 検査器自身の正しさを確かめる開発用クロスチェック」に留めるべきです。

---

### 6. その他の見落とし

1. **「工程の id」と「工程の型（kind）」の分離漏れ**:
   - `actions.py` や `conductor.py` に `run["state"] == "fixing"`・`"surveying"`・`"triaging"` が散在しています。ユーザーが工程 ID を変えたり同じ型を 2 回置いたりしても壊れないよう、コードは `run["state"]`（ID）ではなく型の性質・アクション属性で分岐する規約が必要です。
2. **承認ページの文言が既定フローをハードコードしている**:
   - [_build_presentation](../../../skills/atelier/atelier/actions.py#L2561-L2640) が `before` / `after` に固定の工程順文字列を直書きしています。カスタムフロー（例：Mutation を外したフロー）で承認ページに嘘の次工程が出ます。
3. **即時遷移（`act` が outcome を返す）の無限ループ対策**:
   - `next` の中でアクションを出さずに遷移が連鎖する構造のため、ユーザー編集で「アクションを出さないサイクル（silent loop）」を作ると無限再帰になります。検査器での silent cycle 検出と、エンジン側の連続自動遷移上限が必要です。
4. **BFS 検査器のカウンタ爆発対策**:
   - 既定フローが 464 状態なのは `max_entries: 1` のおかげです。ユーザーが `max_entries` 無しでループを書くと、進入回数カウンタが無限に増えて BFS が停止しません。各工程のカウンタを `max_entries + 1` で飽和（cap）させ、さらに総状態数の上限で打ち切ってエラーにする設計が必須です。
5. **カスタムフローでの再開（Q8）と報告のトレーサビリティ**:
   - Q8 の「写しが合わなければ『今の既定のフローで続ける』を選ぶ」は、現在位置の工程 ID が既定フローに存在しない場合の遷移先が未定義です。
   - 報告・承認ページに「既定フローかカスタムフローか（どの工程が外れているか）」を出さないと、後で「なぜ Mutation や見直しが走らなかったのか」を追えなくなります。
6. **仕様メモ間の未整理**:
   - [grill-round-2.md](../../../docs/specs/flow-engine-notes/grill-round-2.md) は「まだ決まっていない下書き」のはずですが各問に「➡️ はい」が入っており、しかも整理案 1 と内容が食い違っています。実装仕様に進む前に、24 状態維持か 17 工程統合かを最優先で一本化すべきです。

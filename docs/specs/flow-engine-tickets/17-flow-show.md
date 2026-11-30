# 17: `flow show` で図を出す

仕様: `docs/specs/flow-engine.md`（モジュールの「図の書き出し」、Testing Decisions の seam 2）。PR 4 に入る。

**What to build:** `flow show <ファイル>` で、フロー定義から Mermaid の状態の図を出す。工程は表示名、遷移は結果の名前で書き、段（`phase`）ごとに色分けする。never の規則は、検査用の `%% never` の行（描画すると見えない）に加えて、図の下に見える一覧として並べる。

**Blocked by:** 05

**Status:** ready-for-agent

- [ ] 既定のフロー定義の図が、期待した原稿と同じ
- [ ] 描画した図の下に、never の規則の文が一覧で見える
- [ ] 既定でないフロー定義の図に、外した工程が出ず、足した工程が出る

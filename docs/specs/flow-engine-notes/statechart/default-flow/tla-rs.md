# tla-rs (tla-checker 0.24.11) で DefaultFlow.tla を検査した結果（2026-11-29）

```
Checking spec: DefaultFlow.tla
  Extends: Naturals
  Variables: st, acc, mut, specOk, planOk, fixOk, needData, dataReady, locked, ommAsked, nReview, nFix, nMut, finalStarted, ret, replanOk
  Invariants: 13

  Computing initial states...
  Found 4 initial states
  Starting exploration (limit: 1000000 states)...
  Exploring states...
Model checking complete. No errors found.

  Reachable states: 736
  Transitions: 1488
  Max depth: 20
  Time: 0.068s
```

## 危ない編集の例（DefaultFlow.tla の 1 行だけを変えた写し）

| 編集 | 止めた規則 |
|---|---|
| 「直すものが無い」の行き先に計画を足す | ReturnWithoutAsking |
| Red の確認の後、鍵をかけずに作る | BuildBeforeLock |
| 受け入れを先に置かない run でも受け入れテストを作る | AcceptanceWithoutToggle |
| データの用意を消し、計画の承認から直に作る | BuildBeforeData |
| 最後の検査の後に、直す一覧の承認へ戻る | SecondFixStage |

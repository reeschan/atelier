# 18: 文書とアーキテクチャ図を直す

仕様: `docs/specs/flow-engine.md`（移す順の 4 段目、Further Notes）。PR 4 に入る。

**What to build:** SKILL.md・用語集・守りの規則の文書を、エンジンと編集できるフロー定義の形に合わせて書き直す（`start --flow`・`flow check`・`flow show`、フロー定義の置き場、never の規則の 2 層）。README のアーキテクチャ図は、進行役が遷移表を持つと書いているので、arch-diagram で描き直す（SVG を直に書き換えない）。

**Blocked by:** 14, 15, 16, 17

**Status:** ready-for-agent

- [ ] SKILL.md が新しいコマンドとフロー定義の置き場を書いている
- [ ] 用語集と守りの規則の文書が、エンジン・工程の型・フロー定義の言葉で書かれている
- [ ] README（英語・日本語）のアーキテクチャ図と alt テキストが、エンジンとフロー定義の形になっている

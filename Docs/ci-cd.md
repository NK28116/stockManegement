# CI/CDパイプライン設計

## CI (継続的インテグレーション)
`.github/workflows/test.yml` (Tests) が lint・format チェック・pytest (ブラウザテストを含む) を Python 3.11 / 3.12 で実行する。

| きっかけ | Tests | デプロイ |
| --- | --- | --- |
| develop / main 向けの PR | 実行 | なし |
| develop への push | 実行 | なし |
| main への push | deploy-gce.yml から実行 | Tests が通ったら GCE |
| 手動実行 (Tests) | 指定ブランチで実行 | なし |
| 手動実行 (Build and Deploy to Cloud Run) | 実行 | Tests が通り、かつ main のとき Cloud Run |

シークレット混入の検査は `.github/workflows/secret-scan.yml` がすべての push と PR で行う。

## CD (継続的デリバリー)
- GCE: `.github/workflows/deploy-gce.yml`。main への push で Tests を呼び、成功したときだけデプロイする。手順は Docs/DEPLOY_GCE.md。
- Cloud Run: `.github/workflows/google-cloudrun-docker.yml`。手動実行のみ。Tests が成功し、かつ main のときだけデプロイする。
- テストが失敗した場合、どちらもデプロイしない。

## 推奨するリポジトリ設定
- main と develop のブランチ保護で、Tests の `test (3.11)` と `test (3.12)` を必須チェックにする。

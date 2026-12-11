
# Github Actions
常に備えておきたい非常に便利な機能は、複数のプラットフォームで同時にコードをテストする完全自動化されたプラットフォームです。ここでは Github Actions を使用しています。設定は `.github/workflows` フォルダに格納されています。

## 現在のワークフロー

- `main.yml`: コードの正確性を確認します。PR と push のたびに、コードスタイルのチェック、Linux でのテスト、Docker イメージのビルドと Trivy によるスキャン (`docker-scan`) を行います。タグの push、週 1 回の定期実行 (月曜 00:00 UTC)、手動実行 (`gh workflow run main.yml --ref <branch>`) では、macOS と Windows のフルマトリクスも実行します。
- `docker-scan.yml`: 実行用の Docker イメージをビルドし、Trivy で CRITICAL / HIGH が見つかれば失敗する再利用ワークフローです。`main.yml` とリリース用ワークフローの両方から呼ばれるので、ベースイメージ側の脆弱性はリリースを止める前に CI で見つかります。
- `pypi-publish.yml` (表示名 **Release**): GitHub Release を公開したときに動きます。先に Docker スキャンとパッケージのビルドを行い、両方が通ったときだけ PyPI と GHCR に公開します。
- `docs.yml`: 更新されたドキュメントを `gh-pages` ブランチに自動デプロイします。
- `compatibility.yml`: netmiko / scrapli / ansible との相互運用テストです。手動実行のみです (`gh workflow run compatibility.yml --ref <branch>`)。

## リリース手順

1. `pyproject.toml` の `version` を上げて `uv lock` を実行し、changelog (`docs/changelog.md` と `docs/changelog.ja.md`) に `## vX.Y.Z - YYYY-MM-DD` の見出しを付けます。これを `main` に merge します。
2. タグを付ける `main` の commit で `main.yml` が **`docker-scan` も含めて** 成功していることを確認します。
3. その commit に注釈付きタグ `vX.Y.Z` を push し、GitHub Release を公開します。Release ワークフローが PyPI と GHCR に公開します。

Release ワークフローが失敗したとき:

- **Docker スキャンかパッケージのビルドで失敗した:** まだどこにも公開されていません。`main` で問題を直し、GitHub Release とタグを削除してから、直した commit に同じバージョンでタグを付け直して Release を公開し直します。
- **ゲートを通ったあとに公開ジョブが失敗した** (レジストリの一時障害など): 失敗した run を開いて **Re-run failed jobs** を実行します。公開済みのジョブは再実行されないので、バージョンは変わりません。

## ワークフローのローカルテスト
ワークフローを変更する場合、1000回のプルリクエストやコミットを行う代わりに、ワークフローをローカルで実行することが可能です（推奨されます）。そのためには `act` パッケージをインストールする必要があります。詳細は[公式ドキュメント](https://nektosact.com/)を参照してください。`act` コマンドでワークフローをローカルで実行できます。それだけです！

!!! tip
    完全なコマンドは: **`act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`**

!!! failure
    現在、デフォルトのランナーは動作しません。`ghcr.io/catthehacker/ubuntu:act-latest` の使用が推奨されます。そのため完全なコマンドは `act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest` です。この場合、イメージはかなり大きくなりますが...動作します。また、こちらの [Github のお知らせ](https://github.blog/changelog/2024-03-07-github-actions-all-actions-will-run-on-node20-instead-of-node16-by-default/)も参照してください。


# Github Actions
常に備えておきたい非常に便利な機能は、複数のプラットフォームで同時にコードをテストする完全自動化されたプラットフォームです。ここでは Github Actions を使用しています。設定は `.github/workflows` フォルダに格納されています。

## 現在のワークフロー

- `main.yml`: コードの正確性を確認します。PR と push のたびに、コードスタイルのチェック、Linux でのテスト、Docker イメージのビルドと Trivy によるスキャン (`docker-scan`) を行います。タグの push、週 1 回の定期実行 (月曜 00:00 UTC)、手動実行 (`gh workflow run main.yml --ref <branch>`) では、macOS と Windows のフルマトリクスも実行します。
- `docker-scan.yml`: 実行用の Docker イメージをビルドし、Trivy で修正版のある CRITICAL / HIGH が見つかれば失敗する再利用ワークフローです。`main.yml` とリリース用ワークフローの両方から呼ばれるので、ベースイメージ側の脆弱性はリリースを止める前に CI で見つかります。
- `pypi-publish.yml` (表示名 **Release**): GitHub Release を公開したときに動きます。先に Docker スキャンとパッケージのビルドを行い、GHCR にイメージを push してから、最後に PyPI にアップロードします。
- `docs.yml`: 更新されたドキュメントを `gh-pages` ブランチに自動デプロイします。
- `compatibility.yml`: netmiko / scrapli / ansible との相互運用テストです。手動実行のみです (`gh workflow run compatibility.yml --ref <branch>`)。

## リリース手順

1. `pyproject.toml` の `version` を上げて `uv lock` を実行し、changelog (`docs/changelog.md` と `docs/changelog.ja.md`) に `## vX.Y.Z - YYYY-MM-DD` の見出しを付けます。これを `main` に merge します。
2. タグを付ける `main` の commit で `main.yml` が **`docker-scan` も含めて** 成功していることを確認します。`docker-scan` は必須チェックにしていません (ベースイメージの脆弱性はほとんどの PR と無関係なので、merge を止めるべきではない)。そのため、ここで確認する必要があります。
3. その commit に注釈付きタグ `vX.Y.Z` を push します。タグの push で `main.yml` がもう一度走り、今度は macOS / Windows のフルマトリクスも実行されます。**この run が成功するまで待ちます。**
4. そのタグで GitHub Release を公開します。Release ワークフローは、イメージのスキャン、パッケージのビルド、タグと `pyproject.toml` のバージョンの一致確認を行い、GHCR にイメージを push してから、最後に PyPI にアップロードします。

Docker のゲートが失敗にするのは、修正版のある CRITICAL / HIGH の検出だけです。修正版がまだない検出ではリリースは止まりません (Security タブには表示されます)。

Docker の共通タグ (`latest`、`X`、`X.Y`) は、そのリリースがそれぞれの範囲で最新の正式版のときだけ動きます。古いリリースを再実行しても、共通タグが古い版に戻ることはありません。

Release ワークフローが失敗したとき:

- **PyPI に何も出ていない** (スキャン、ビルド、バージョンの確認、Docker の push のどれかで失敗した): そのバージョンはまだ使えます。
    - こちらの変更が不要な場合 (一時的なエラーや、その後ベースイメージ側で修正された場合) は、失敗した run を開いて **Re-run failed jobs** を実行します。
    - 修正に変更が必要な場合は、`main` で直してから、GitHub Release とタグを削除し (`git tag -d vX.Y.Z` と `git push origin :refs/tags/vX.Y.Z`)、直した commit に同じバージョンでタグを付け直して Release を公開し直します。失敗した run がすでに GHCR に push したイメージは上書きされます。
- **PyPI へのアップロードだけが失敗した** (PyPI の障害など): **Re-run failed jobs** を実行します。成功済みのジョブは再実行されず、PyPI にすでにあるファイルはスキップされるので、バージョンは変わりません。

## ワークフローのローカルテスト
ワークフローを変更する場合、1000回のプルリクエストやコミットを行う代わりに、ワークフローをローカルで実行することが可能です（推奨されます）。そのためには `act` パッケージをインストールする必要があります。詳細は[公式ドキュメント](https://nektosact.com/)を参照してください。`act` コマンドでワークフローをローカルで実行できます。それだけです！

!!! tip
    完全なコマンドは: **`act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`**

!!! failure
    現在、デフォルトのランナーは動作しません。`ghcr.io/catthehacker/ubuntu:act-latest` の使用が推奨されます。そのため完全なコマンドは `act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest` です。この場合、イメージはかなり大きくなりますが...動作します。また、こちらの [Github のお知らせ](https://github.blog/changelog/2024-03-07-github-actions-all-actions-will-run-on-node20-instead-of-node16-by-default/)も参照してください。

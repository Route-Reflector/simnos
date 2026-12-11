
# Github Actions
常に備えておきたい非常に便利な機能は、複数のプラットフォームで同時にコードをテストする完全自動化されたプラットフォームです。ここでは Github Actions を使用しています。設定は `.github/workflows` フォルダに格納されています。

## 現在のワークフロー

- `main.yml`: コードの正確性を確認します。PR と push のたびに、コードスタイルのチェック、Linux でのテスト、Docker イメージのビルドと Trivy によるスキャン (`docker-scan`) を行います。タグの push、週 1 回の定期実行 (月曜 00:00 UTC)、手動実行 (`gh workflow run main.yml --ref <branch>`) では、macOS と Windows のフルマトリクスも実行します。週 1 回の定期実行はデフォルトブランチ (`main`) でしか走らないので、`2.x` ではリリース前に手動実行します。
- `docker-scan.yml`: 実行用の Docker イメージをビルドし、Trivy で修正版のある CRITICAL / HIGH の脆弱性か、イメージ内の CRITICAL / HIGH の秘密情報が見つかれば失敗する再利用ワークフローです。`main.yml` とリリース用ワークフローの両方から呼ばれるので、ベースイメージ側の脆弱性はリリースを止める前に CI で見つかります。
- `pypi-publish.yml` (表示名 **Release**): GitHub Release を公開したときに動きます。先にゲート (Docker スキャン、パッケージのビルド、タグと PyPI の確認) を通し、GHCR にイメージを push してから、最後に PyPI にアップロードします。詳しくは下の「リリース手順」を参照してください。
- `docs.yml`: 更新されたドキュメントを `gh-pages` ブランチに自動デプロイします。
- `compatibility.yml`: netmiko / scrapli / ansible との相互運用テストです。手動実行のみです (`gh workflow run compatibility.yml --ref <branch>`)。

## リリース手順

Release ワークフローが公開するのは正式版 (`vX.Y.Z`) だけです。リリース候補は GitHub Release を作らず、git タグだけで出します。

ここは `2.x` 保守ブランチです。v2 のリリース (critical / security 修正のみ) は `main` ではなく `2.x` から出します。v2 のリリースは Docker の `2` / `2.Y` タグを動かしますが、`latest` は動かさず、最新の v3 を指したままになります。

1. `pyproject.toml` の `version` を上げて `uv lock` を実行し、changelog (`docs/changelog.md`) に `## vX.Y.Z - YYYY-MM-DD` の見出しを付けます。これを `2.x` に merge します。
2. タグを付ける `2.x` の commit で `main.yml` が **`docker-scan` も含めて** 成功していることを確認します。`docker-scan` は必須チェックにしていません (ベースイメージの脆弱性はほとんどの PR と無関係なので、merge を止めるべきではない)。そのため、ここで確認する必要があります。
3. その commit に注釈付きタグ `vX.Y.Z` を push します。タグの push で `main.yml` がもう一度走り、今度は macOS / Windows のフルマトリクスも実行されます。**この run が成功するまで待ちます。**
4. そのタグで GitHub Release を公開します (プレリリース扱いにはしない)。リリースは 1 つずつ公開します。

このあと Release ワークフローは次の順に動きます。

1. **ゲート:** Docker スキャン、パッケージのビルド、タグの確認 (正式版の `vX.Y.Z` で `pyproject.toml` のバージョンと一致し、Release がプレリリース扱いでないこと)、このバージョンのファイルが中身の違う形で PyPI にすでにないことの確認。
2. **Docker 公開ジョブ:** `linux/amd64` / `linux/arm64` のイメージをビルドして GHCR に push します。
3. **PyPI 公開ジョブ:** パッケージをアップロードします。PyPI は同じバージョンを二度受け付けない一方、GHCR のタグは push し直せるので、PyPI を最後にしています。

Docker スキャンが見る範囲:

- 失敗にするのは、修正版のある CRITICAL / HIGH の脆弱性と、イメージ内に見つかった CRITICAL / HIGH の秘密情報です。修正版がまだない脆弱性ではリリースは止まりません (SARIF のアップロードに成功していれば Security タブに表示されます)。
- スキャンするのは `linux/amd64` のイメージだけで、Docker 公開ジョブは両方のイメージを作り直します。`linux/arm64` 固有の検出や、作り直しで生じた差は、ゲートでは検査しません。

Docker の共通タグ (`latest`、`X`、`X.Y`) は、そのリリースがそれぞれの範囲で最新の正式版のときだけ動きます。判定は git タグで行うので、新しい版の git タグが残っている限り、古いリリースを再実行しても共通タグが古い版に戻ることはありません。PyPI に何も出さずにやめたリリースは、git タグを削除してください。残っていると、そのタグが新しく見えるため、それより古い版のリリースで共通タグが動かなくなります (git タグを削除しても、GHCR にすでに push したものは消えません)。これは現在のワークフローで出したリリースの話で、再実行はそのタグ時点のワークフローで動きます。

Release ワークフローが失敗したときは、まずそのバージョンのファイルが PyPI にあるか確認します (`https://pypi.org/project/simnos/X.Y.Z/`)。

- **このバージョンのファイルを PyPI が一度も受け取っていない:** そのバージョンはまだ使えます (run が GHCR に push したイメージは、あとで上書きされます)。
    - こちらの変更が不要な場合 (一時的なエラーや、その後ベースイメージ側で修正された場合): 失敗した run を開いて **Re-run failed jobs** を実行します。run がキャンセル扱いで終わっている場合は **Re-run all jobs** を使います。再実行は 30 日以内なら可能です。
    - Release を誤ってプレリリース扱いにしていた場合: GitHub Release だけを削除し (タグは残す)、プレリリースの指定を外して公開し直します。再実行しても同じイベントが繰り返されるだけです。
    - 修正に変更が必要な場合: `2.x` で直してから、GitHub Release とタグを削除し (`git tag -d vX.Y.Z` と `git push origin :refs/tags/vX.Y.Z`)、直した commit で同じバージョンのまま手順 3〜4 をやり直します (タグを push し、その `main.yml` の run を待ってから Release を公開)。
- **PyPI にファイルが一部または全部ある:** タグは動かしません。
    - アップロードが途中までで、変更も不要な場合: **Re-run failed jobs** を実行します。PyPI は同じ内容のファイルをもう一度受け付け、残りを追加します。PyPI は公開から 14 日を過ぎたリリースへのファイル追加を拒否するので、早めに行います。
    - それ以外 (変更が必要、または PyPI 上のファイルがビルドと異なる): 次のバージョンで出します。

## ワークフローのローカルテスト
ワークフローを変更する場合、1000回のプルリクエストやコミットを行う代わりに、ワークフローをローカルで実行することが可能です（推奨されます）。そのためには `act` パッケージをインストールする必要があります。詳細は[公式ドキュメント](https://nektosact.com/)を参照してください。`act` コマンドでワークフローをローカルで実行できます。それだけです！

!!! tip
    完全なコマンドは: **`act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`**

!!! failure
    現在、デフォルトのランナーは動作しません。`ghcr.io/catthehacker/ubuntu:act-latest` の使用が推奨されます。そのため完全なコマンドは `act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest` です。この場合、イメージはかなり大きくなりますが...動作します。また、こちらの [Github のお知らせ](https://github.blog/changelog/2024-03-07-github-actions-all-actions-will-run-on-node20-instead-of-node16-by-default/)も参照してください。

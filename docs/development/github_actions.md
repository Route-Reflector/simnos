
# Github actions
A really nice feature to have always is a fully automated platform which tests the code in multiple platforms at once. In this case we are using Github Actions to do so. The configuration is stored in the `.github/workflows` folder.

## Current workflows

- `main.yml`: It ensures the correctness of the code. On every pull request and push it checks the code style, runs the test suite on Linux, builds the Docker image, and scans it with Trivy (`docker-scan`). Tag pushes, the weekly schedule (Monday 00:00 UTC) and manual runs (`gh workflow run main.yml --ref <branch>`) also run the full matrix on macOS and Windows.
- `docker-scan.yml`: A reusable workflow that builds the runtime Docker image and fails on a CRITICAL / HIGH vulnerability that has a fixed version, or on a secret found in the image. It is called by `main.yml` and by the release workflow, so a vulnerability in the base image shows up in CI before it can block a release.
- `pypi-publish.yml` (shown as **Release**): Runs when a GitHub Release is published. It runs the Docker scan and the package build first, then pushes the image to GHCR, and uploads to PyPI last.
- `docs.yml`: It deploys automatically a newly updated documentation to the `gh-pages` branch.
- `compatibility.yml`: Interop tests against netmiko / scrapli / ansible. Manual runs only (`gh workflow run compatibility.yml --ref <branch>`).

## Releasing

The Release workflow publishes final versions only (`vX.Y.Z`). Release candidates are shipped as git tags without a GitHub Release.

1. Bump `version` in `pyproject.toml`, run `uv lock`, and give the changelog (`docs/changelog.md` and `docs/changelog.ja.md`) a `## vX.Y.Z - YYYY-MM-DD` heading. Merge this to `main`.
2. Check that `main.yml` on the `main` commit you will tag is green, **including `docker-scan`**. `docker-scan` is not a required check (a vulnerability in the base image is unrelated to most pull requests, so it should not block their merge), which is why it has to be checked here.
3. Push an annotated tag `vX.Y.Z` on that commit. The tag push runs `main.yml` again, this time with the macOS / Windows full matrix. **Wait until that run is green.**
4. Publish a GitHub Release for the tag (not marked as a pre-release). The Release workflow scans the image, builds the package and checks the tag (a final `vX.Y.Z` that matches the `pyproject.toml` version), then pushes the image to GHCR, and uploads to PyPI last. Publish one release at a time.

What the gates cover:

- The Docker gate fails on CRITICAL / HIGH vulnerabilities that have a fixed version, and on secrets found in the image. A vulnerability with no fix yet does not block the release; it is still listed in the Security tab.
- The gate scans the `linux/amd64` image only, and the published `linux/amd64` / `linux/arm64` images are built again in the publish job. Base-image vulnerabilities, the usual cause of a failure, are shared by both architectures.
- The shared Docker tags (`latest`, `X`, `X.Y`) move only when the release is the newest final version in their scope, judged by the git tags, so re-running an older release does not point them back at it. Delete the tag of a release you abandon, or it keeps newer-looking tags from moving. This applies to releases made with the current workflow; a re-run uses the workflow of its own tag.

If the Release workflow fails, first check what PyPI already has for the version (`https://pypi.org/project/simnos/X.Y.Z/`):

- **No file on PyPI:** the version can still be used (an image the run pushed to GHCR is overwritten later).
    - If no change is needed on our side (a transient error, or a base image fixed upstream since), open the failed run and use **Re-run failed jobs** (possible for 30 days).
    - If the fix needs a change, fix it on `main`, delete the GitHub Release and the tag (`git tag -d vX.Y.Z` and `git push origin :refs/tags/vX.Y.Z`), then repeat steps 3–4 on the fixed commit with the same version: push the tag, wait for its `main.yml` run, and publish the Release.
- **Some or all files on PyPI:** do not move the tag. Use **Re-run failed jobs**: the jobs that already succeeded are not run again, and files already on PyPI with the same content are skipped. The publish job stops if a file on PyPI differs from the build. If the failure cannot be fixed without a change, release the next version.

## Testing workflows locally
In the case that you want to change any of the workflows, instead of doing 1000 pull-requests or commits to try it out, it is possible (and recommended) to run the workflows locally. To do so, you need to install the `act` package. Refer to their [official documentation](https://nektosact.com/) for more information. With the command `act` you can run the workflows locally. That's all!

!!! tip
    The full command is: **`act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`**

!!! failure
    Currently, the default runner does not work. It is recommended to use the `ghcr.io/catthehacker/ubuntu:act-latest`. Therefore the full command is `act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`. In this case the image is way larger... but it works. As well see this [Github notice](https://github.blog/changelog/2024-03-07-github-actions-all-actions-will-run-on-node20-instead-of-node16-by-default/).

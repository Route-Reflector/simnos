
# Github actions
A really nice feature to have always is a fully automated platform which tests the code in multiple platforms at once. In this case we are using Github Actions to do so. The configuration is stored in the `.github/workflows` folder.

## Current workflows

- `main.yml`: It ensures the correctness of the code. On every pull request and push it checks the code style, runs the test suite on Linux, builds the Docker image, and scans it with Trivy (`docker-scan`). Tag pushes, the weekly schedule (Monday 00:00 UTC) and manual runs (`gh workflow run main.yml --ref <branch>`) also run the full matrix on macOS and Windows.
- `docker-scan.yml`: A reusable workflow that builds the runtime Docker image and fails on a CRITICAL / HIGH Trivy finding that has a fixed version. It is called by `main.yml` and by the release workflow, so a vulnerability in the base image shows up in CI before it can block a release.
- `pypi-publish.yml` (shown as **Release**): Runs when a GitHub Release is published. It runs the Docker scan and the package build first, then pushes the image to GHCR, and uploads to PyPI last.
- `docs.yml`: It deploys automatically a newly updated documentation to the `gh-pages` branch.
- `compatibility.yml`: Interop tests against netmiko / scrapli / ansible. Manual runs only (`gh workflow run compatibility.yml --ref <branch>`).

## Releasing

1. Bump `version` in `pyproject.toml`, run `uv lock`, and give the changelog (`docs/changelog.md` and `docs/changelog.ja.md`) a `## vX.Y.Z - YYYY-MM-DD` heading. Merge this to `main`.
2. Check that `main.yml` on the `main` commit you will tag is green, **including `docker-scan`**. `docker-scan` is not a required check (a vulnerability in the base image is unrelated to most pull requests, so it should not block their merge), which is why it has to be checked here.
3. Push an annotated tag `vX.Y.Z` on that commit. The tag push runs `main.yml` again, this time with the macOS / Windows full matrix. **Wait until that run is green.**
4. Publish a GitHub Release for the tag. The Release workflow scans the image, builds the package and checks that the tag matches the `pyproject.toml` version, then pushes the image to GHCR, and only then uploads to PyPI.

The Docker gate fails on CRITICAL / HIGH findings that have a fixed version. A finding with no fix yet does not block the release; it is still listed in the Security tab.

The shared Docker tags (`latest`, `X`, `X.Y`) move only when the release is the newest final version in their scope, so re-running an older release does not point them back at it.

If the Release workflow fails:

- **Nothing reached PyPI** (the scan, the build, the version check or the Docker push failed): the version can still be used.
    - If no change is needed on our side (a transient error, or a base image that has been fixed upstream since), open the failed run and use **Re-run failed jobs**.
    - If the fix needs a change, fix it on `main`, then delete the GitHub Release and the tag (`git tag -d vX.Y.Z` and `git push origin :refs/tags/vX.Y.Z`), tag the fixed commit with the same version, and publish the Release again. An image the failed run may already have pushed to GHCR is overwritten.
- **Only the PyPI upload failed** (for example a PyPI outage): use **Re-run failed jobs**. The jobs that already succeeded are not run again, and files that are already on PyPI are skipped, so the version does not change.

## Testing workflows locally
In the case that you want to change any of the workflows, instead of doing 1000 pull-requests or commits to try it out, it is possible (and recommended) to run the workflows locally. To do so, you need to install the `act` package. Refer to their [official documentation](https://nektosact.com/) for more information. With the command `act` you can run the workflows locally. That's all!

!!! tip
    The full command is: **`act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`**

!!! failure
    Currently, the default runner does not work. It is recommended to use the `ghcr.io/catthehacker/ubuntu:act-latest`. Therefore the full command is `act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`. In this case the image is way larger... but it works. As well see this [Github notice](https://github.blog/changelog/2024-03-07-github-actions-all-actions-will-run-on-node20-instead-of-node16-by-default/).

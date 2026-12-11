
# Github actions
A really nice feature to have always is a fully automated platform which tests the code in multiple platforms at once. In this case we are using Github Actions to do so. The configuration is stored in the `.github/workflows` folder.

## Current workflows

- `main.yml`: It ensures the correctness of the code. On every pull request and push it checks the code style, runs the test suite on Linux, builds the Docker image, and scans it with Trivy (`docker-scan`). Tag pushes, the weekly schedule (Monday 00:00 UTC) and manual runs (`gh workflow run main.yml --ref <branch>`) also run the full matrix on macOS and Windows.
- `docker-scan.yml`: A reusable workflow that builds the runtime Docker image and fails on a CRITICAL / HIGH Trivy finding. It is called by `main.yml` and by the release workflow, so a vulnerability in the base image shows up in CI before it can block a release.
- `pypi-publish.yml` (shown as **Release**): Runs when a GitHub Release is published. It runs the Docker scan and the package build first, and publishes to PyPI and to GHCR only after both pass.
- `docs.yml`: It deploys automatically a newly updated documentation to the `gh-pages` branch.
- `compatibility.yml`: Interop tests against netmiko / scrapli / ansible. Manual runs only (`gh workflow run compatibility.yml --ref <branch>`).

## Releasing

1. Bump `version` in `pyproject.toml`, run `uv lock`, and give the changelog (`docs/changelog.md` and `docs/changelog.ja.md`) a `## vX.Y.Z - YYYY-MM-DD` heading. Merge this to `main`.
2. Check that `main.yml` on the `main` commit you will tag is green, **including `docker-scan`**.
3. Push an annotated tag `vX.Y.Z` on that commit and publish a GitHub Release for it. The Release workflow then publishes to PyPI and GHCR.

If the Release workflow fails:

- **Docker scan or package build failed:** nothing has been published. Fix the problem on `main`, delete the GitHub Release and the tag, then tag the fixed commit with the same version and publish the Release again.
- **A publish job failed after the gates passed** (for example a registry outage): open the failed run and use **Re-run failed jobs**. The job that already published is not run again, so the version does not change.

## Testing workflows locally
In the case that you want to change any of the workflows, instead of doing 1000 pull-requests or commits to try it out, it is possible (and recommended) to run the workflows locally. To do so, you need to install the `act` package. Refer to their [official documentation](https://nektosact.com/) for more information. With the command `act` you can run the workflows locally. That's all!

!!! tip
    The full command is: **`act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`**

!!! failure
    Currently, the default runner does not work. It is recommended to use the `ghcr.io/catthehacker/ubuntu:act-latest`. Therefore the full command is `act -P ubuntu-latest=ghcr.io/catthehacker/ubuntu:act-latest`. In this case the image is way larger... but it works. As well see this [Github notice](https://github.blog/changelog/2024-03-07-github-actions-all-actions-will-run-on-node20-instead-of-node16-by-default/).

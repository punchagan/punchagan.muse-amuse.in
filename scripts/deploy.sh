#!/bin/bash
set -ex

PUBLIC_DIR="public"
DRAFTS_DIR="drafts"
GIT_URL=$(git remote get-url origin)

pushd "$(dirname "${0}")/.."

# Refresh the (unused-by-the-build, reference-only) org copy of all posts
emacsclient -e "(pc/export-blog-posts)" || echo "Skipping blog-posts.org export - emacsclient unreachable"

# Ensure theme is using our local changes
set +e
grep theme.*\"er\" config.toml
USING_ER_THEME=$?
set -e
if [ $USING_ER_THEME -eq 0 ]; then
    grep -q develop themes/er/.git/HEAD
fi

# The newsletter's GitHub Action, and GitHub Pages itself, both build
# from origin's checked-out branch - not from this working tree. Make
# sure posts and assets actually make it there before deploying,
# otherwise the newsletter/site can silently diverge from what you
# think you just published.
CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD)

if [ "${CURRENT_BRANCH}" != "master" ]; then
    echo "Currently on '${CURRENT_BRANCH}', not 'master' - this would build and force-push THIS branch's content to production (gh-pages)."
    read -rp "Continue anyway? [y/N] " branch_answer
    case $branch_answer in
        [yY]* ) ;;
        * ) echo "Aborting."; exit 1;;
    esac
fi

git fetch origin "${CURRENT_BRANCH}"

# The newsletter GitHub Action commits "Record newsletter send" straight
# to GitHub - but `origin` fetches from muse-amuse.in (its push goes to
# both, its fetch only to muse-amuse.in), so that commit never shows up
# via `git fetch origin`. Fetch the "github" remote explicitly and
# fast-forward onto it, so we don't push local history that's missing
# it (which would make the github half of `git push origin` a
# non-fast-forward and fail after the muse-amuse.in half already went
# through).
if git remote | grep -qx github; then
    git fetch github "${CURRENT_BRANCH}"
    BEHIND_GITHUB=$(git rev-list "HEAD..github/${CURRENT_BRANCH}" | wc -l)
    if [ "${BEHIND_GITHUB}" -gt 0 ]; then
        echo "${BEHIND_GITHUB} commit(s) on github/${CURRENT_BRANCH} not in local ${CURRENT_BRANCH} (likely newsletter-bot commits):"
        git log --oneline "HEAD..github/${CURRENT_BRANCH}"
        git merge --ff-only "github/${CURRENT_BRANCH}"
    fi
fi

# Confirm any post that's about to be syndicated via its tags. Before the
# commit and push below, so turning one down leaves nothing to undo.
./scripts/check-feed-tags.sh

set +e
git diff --quiet -- content static content-org
UNSTAGED=$?
git diff --cached --quiet -- content static content-org
STAGED=$?
set -e
UNTRACKED=$(git ls-files --others --exclude-standard -- content static content-org)

if [ $UNSTAGED -ne 0 ] || [ $STAGED -ne 0 ] || [ -n "${UNTRACKED}" ]; then
    echo "Uncommitted changes under content/, static/ or content-org/:"
    git status --short -- content static content-org
    read -rp "Commit these before deploying? [y/N] " answer
    case $answer in
        [yY]* )
            git add content static content-org
            git commit -m "Add/update posts and assets"
            ;;
        * )
            echo "Continuing without committing - anything left uncommitted here won't reach origin, so the newsletter cron and the live site can end up out of sync with what you're about to publish.";;
    esac
fi

AHEAD=$(git rev-list "origin/${CURRENT_BRANCH}..HEAD" -- content static content-org | wc -l)
if [ "${AHEAD}" -gt 0 ]; then
    echo "${AHEAD} commit(s) touching content/static/content-org not yet on origin/${CURRENT_BRANCH}:"
    git log --oneline "origin/${CURRENT_BRANCH}..HEAD" -- content static content-org

    # Catch a post with an inline figure but no `images:` front matter (used
    # for og:image) - easy to forget, e.g. the TODO left in weekly-37.
    CHANGED_POSTS=$(git diff --name-only "origin/${CURRENT_BRANCH}..HEAD" -- 'content/blog/*.md')
    for post in ${CHANGED_POSTS}; do
        if [ -f "${post}" ] && grep -q '{{< *figure' "${post}" && ! grep -qE '^images:\s*\[.+\]' "${post}"; then
            echo "${post} has an image but no 'images:' front matter set (used for og:image)."
            read -rp "Continue publishing without og:image metadata set? [y/N] " image_answer
            case $image_answer in
                [yY]* ) ;;
                * ) echo "Aborting."; exit 1;;
            esac
        fi
    done

    read -rp "Push ${CURRENT_BRANCH} to origin now? [y/N] " push_answer
    case $push_answer in
        [yY]* ) git push origin "${CURRENT_BRANCH}";;
        * ) echo "Not pushing - the newsletter cron and site build won't see these until you do.";;
    esac
fi

# Publish the site (along with drafts)
./hugo.sh --cleanDestinationDir -D -d "${DRAFTS_DIR}"
mkdir -p "${DRAFTS_DIR}/drafts"  # Ensure dir exists, even if no draft posts
# Publish the site *without* drafts
./hugo.sh --cleanDestinationDir -d "${PUBLIC_DIR}"
# Index for search before copying drafts in, so drafts never end up searchable
./pagefind.sh --site "${PUBLIC_DIR}"
cp -a "${DRAFTS_DIR}/drafts" "${PUBLIC_DIR}"
rm -r "${DRAFTS_DIR}"

# Push to GitHub
pushd "${PUBLIC_DIR}"
git init
git add .
git commit -m "Deploy to GitHub Pages" || true
git show --stat --oneline
read -rp "Are you sure you want to publish these changes? [y/N] " answer
case $answer in
    [yY]* ) echo "Okay, running the deploy....";
            git push --force "${GIT_URL}" main:gh-pages;;

    * )     echo "Not deploying...";;
esac
popd

popd

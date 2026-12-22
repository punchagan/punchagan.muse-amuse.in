#!/usr/bin/env bash
# Ask before a post enters a tag feed that other sites syndicate, so using
# these tags is a deliberate choice. Run by deploy.sh.
#
# Compares against the tag pages on the deployed site (gh-pages), not
# against unpushed commits: posts already in a feed aren't asked about
# again, and a post that was pushed by hand still is.
#
# Exits non-zero if any post is turned down.
set -euo pipefail

cd "$(dirname "$0")/.."

declare -A FEEDS=(
  [emacs]="Planet Emacs"
  [blag]="Blaggregator"
)

git fetch --quiet origin gh-pages
live=$(git rev-parse FETCH_HEAD)

for tag in "${!FEEDS[@]}"; do
  tag_page=$(git show "${live}:tags/${tag}/index.html")
  for post in content/blog/*.md; do
    # Older posts have "tags : [...]", newer ones "tags: [...]"
    front_matter=$(awk '/^---$/{n++; next} n==1; n>1{exit}' "$post")
    grep -qE "^tags *:.*\"${tag}\"" <<<"$front_matter" || continue
    if grep -qE '^draft *: *true' <<<"$front_matter"; then continue; fi
    slug=$(basename "$post" .md)
    if grep -qF "/blog/${slug}/" <<<"$tag_page"; then continue; fi

    echo
    echo "NEW in the '${tag}' feed, syndicated to ${FEEDS[$tag]}:"
    echo "  $(grep -m1 '^title' <<<"$front_matter")"
    answer=""
    read -rp "Send this post to ${FEEDS[$tag]}? [y/N] " answer || true
    case $answer in
      [yY]*) ;;
      *)
        echo "Aborting. Remove the '${tag}' tag from ${slug} in the org source (the .md is regenerated from it), re-export, and deploy again."
        exit 1
        ;;
    esac
  done
done

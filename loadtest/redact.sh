# Sourced by the runners: results are committed to a public repo, so the hostname
# and home directory are stripped before they reach a file.
redact() {
  sed -u -E \
    -e "s#${HOME:?}(/[^][:space:],:\"']*)?/#/home/user/#g" \
    -e "s#${HOME}#/home/user#g" \
    -e 's#^(\[[0-9-]+ [0-9:,]+\]) [^/ ]+/#\1 loadtest-host/#'
}

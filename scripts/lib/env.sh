# shellcheck shell=bash
# Load KEY=value files the way Docker reads env files: literally, without executing them.
# (Sourcing a .env with `.` would run it as shell code: spaces, `$` or backticks in a value
# would break the script or execute commands.) Matching surrounding quotes are removed.
load_env() {
    local file="$1" line key value
    [ -f "$file" ] || { echo "missing env file: $file" >&2; return 1; }
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        case "$line" in '' | '#'*) continue ;; esac
        key="${line%%=*}"
        [ "$key" != "$line" ] || continue
        value="${line#*=}"
        key="${key#export }"
        key="${key//[[:space:]]/}"
        [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        if [[ ${#value} -ge 2 && ( "$value" == \"*\" || "$value" == \'*\' ) && "${value:0:1}" == "${value: -1}" ]]; then
            value="${value:1:${#value}-2}"
        fi
        export "$key=$value"
    done < "$file"
}

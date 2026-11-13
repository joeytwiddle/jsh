#!/usr/bin/env bash
set -e

# Show battery state. With "-mini", a compact form suitable for a tmux
# status bar, e.g. "87%\2h34m" (discharging), "87%/0h12m" (charging),
# "Charged" (plugged in and full, or charge limit reached), or "3%_?" (critically low).
# Without "-mini", a verbose "percentage state time_to_end" line.
#
# On Linux: uses upower.
# On macOS: parses pmset -g batt.
#
# Results are cached for 15 seconds, because a tmux status bar runs this once per attached client.
# Parsing uses bash built-ins rather than sed/grep/cut, so a run starts only pmset or upower (security agents inspect every process launch).

cache_seconds=15

main() {
	local now cache_dir cache_file cached_at cached_output
	now="${EPOCHSECONDS:-$(date +%s)}"
	cache_dir="${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp/user-${UID:-$(id -u)}}}"
	cache_dir="${cache_dir%/}/get_power_stats"
	cache_file="$cache_dir/stats${1:+-${1#-}}"
	if [ -f "$cache_file" ] && { read -r cached_at && IFS= read -r cached_output; } < "$cache_file" && [ "$((now - cached_at))" -lt "$cache_seconds" ]
	then
		[ -n "$cached_output" ] && printf '%s\n' "$cached_output"
		return 0
	fi

	result=""
	case "$OSTYPE" in
		darwin*) darwin_stats "$@" ;;
		*) linux_stats "$@" ;;
	esac

	if [ ! -d "$cache_dir" ]
	then mkdir -p "$cache_dir" && chmod 700 "$cache_dir"
	fi
	# Write then rename, so a concurrent reader never sees a half-written file.
	printf '%s\n%s\n' "$now" "$result" > "$cache_file.$$" && mv -f "$cache_file.$$" "$cache_file"
	[ -n "$result" ] && printf '%s\n' "$result"
	return 0
}

darwin_stats() {
	local batt line info="" percentage="" raw_state="" time_str="" state
	batt=$(pmset -g batt 2>/dev/null) || true
	while IFS= read -r line
	do
		case "$line" in
			*InternalBattery*|*Battery-*) info="$line"; break ;;
		esac
	done <<< "$batt"
	[ -z "$info" ] && return 0

	local re_percentage='.*[[:space:]]([0-9]+)%'
	local re_state='%; *([^;]*);'
	local re_time='; *([0-9]+:[0-9]+) remaining'
	[[ $info =~ $re_percentage ]] && percentage="${BASH_REMATCH[1]}"
	[[ $info =~ $re_state ]] && raw_state="${BASH_REMATCH[1]}"
	[[ $info =~ $re_time ]] && time_str="${BASH_REMATCH[1]}"

	# Normalise state to match the Linux vocabulary used below.
	case "$raw_state" in
		discharging)                 state=discharging ;;
		charging)                    state=charging ;;
		charged|'AC attached'|'finishing charge')
		                             state=fully-charged ;;
		*)                           state="$raw_state" ;;
	esac

	if [ "$1" = -mini ]
	then
		local mini_state='?' mini_time='?'
		if [ "$state" = discharging ]
		then mini_state='\'
		elif [ "$state" = charging ]
		then mini_state='/'
		elif [ "$state" = fully-charged ]
		then
			result="Charged"
			return 0
		fi

		[ -n "$time_str" ] && mini_time="${time_str%%:*}h${time_str#*:}m"

		if [ -n "$percentage" ] && [ "$percentage" -lt 7 ] && [ "$state" != charging ]
		then mini_state='_'
		fi

		result="${percentage}%${mini_state}${mini_time}"
	else result="$percentage $state $time_str"
	fi
	return 0
}

linux_stats() {
	local devices line battery_id="" stats state="" time_to_end="" percentage=""
	devices=$(upower -e 2>/dev/null) || true
	while IFS= read -r line
	do
		case "$line" in
			*battery*) battery_id="$line" ;;
		esac
	done <<< "$devices"
	stats=$(upower -i "$battery_id" 2>/dev/null) || true

	local re_state='^ *state: *(.*)$'
	local re_time='^ *time to (full|empty): *(.*)$'
	local re_percentage='^ *percentage: *(.*)$'
	while IFS= read -r line
	do
		if [ -z "$state" ] && [[ $line =~ $re_state ]]
		then state="${BASH_REMATCH[1]}"
		elif [ -z "$time_to_end" ] && [[ $line =~ $re_time ]]
		then time_to_end="${BASH_REMATCH[2]}"
		elif [ -z "$percentage" ] && [[ $line =~ $re_percentage ]]
		then percentage="${BASH_REMATCH[1]}"
		fi
	done <<< "$stats"
	# A charge limit (e.g. conservation mode) makes upower report pending-charge
	# indefinitely; normalise it to fully-charged, like darwin_stats does.
	case "$state" in pending-charge) state=fully-charged ;; esac
	[ -z "$time_to_end" ] && time_to_end='?'

	if [ "$1" = -mini ]
	then
		local mini_state='?' mini_time mini_percentage
		if [ "$state" = "discharging" ]
		then mini_state='\'
		elif [ "$state" = "charging" ]
		then mini_state='/'
		elif [ "$state" = "fully-charged" ]
		then
			result="Charged"
			return 0
		fi

		mini_time="$time_to_end"
		local re_decimals='^([^.]*)\.[0-9]*(.*)$'
		[[ $mini_time =~ $re_decimals ]] && mini_time="${BASH_REMATCH[1]}${BASH_REMATCH[2]}"
		mini_time="${mini_time/ hours/h}"
		mini_time="${mini_time/ minutes/m}"
		mini_time="${mini_time/ seconds/s}"
		mini_percentage="${percentage%%[.%]*}"

		if [ -n "$mini_percentage" ] && [ "$mini_percentage" -lt 7 ] && [ ! "$state" = "charging" ]
		then mini_state='_'
		fi

		result="${mini_percentage}%${mini_state}${mini_time}"
	else result="$percentage $state $time_to_end"
	fi
	return 0
}

main "$@"

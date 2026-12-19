#!/usr/bin/perl
use strict;
use warnings;
use utf8;
use open qw(:std :encoding(UTF-8));

use CGI;
use HTML::Template;
use Config::Simple;
use JSON;
use POSIX qw(strftime);
use Time::Local qw(timegm);
use FindBin qw($Bin);
use File::Path qw(make_path);
use Encode qw(encode decode FB_CROAK);
use LoxBerry::System;
use LoxBerry::Web;


# Optional LoxBerry session logging for user-triggered web actions.
# Kept optional so the web frontend still works if the logging module cannot be loaded.
our ($lbplogdir, $lbpplugindir);
my $vlx_lb_log_available = eval {
    require LoxBerry::Log;
    LoxBerry::Log->import();
    1;
};
my $vlx_lb_log_active = 0;

sub vlx_lb_log_start {
    my ($name, $title) = @_;
    return if !$vlx_lb_log_available;
    eval {
        my $logdir = $lbplogdir || '/opt/loxberry/log/plugins/vlx2mqtt';
        my $pkg = $lbpplugindir || 'vlx2mqtt';
        my $log = LoxBerry::Log->new(
            name    => $name || 'Admin-UI',
            package => $pkg,
            logdir  => $logdir,
            addtime => 1,
        );
        $log->default;
        main::LOGSTART($title || 'VLX2MQTT Admin-UI');
        $vlx_lb_log_active = 1;
    };
}

sub vlx_lb_log_msg {
    my ($level, $msg) = @_;
    return if !$vlx_lb_log_active;
    $msg = '' if !defined $msg;
    eval {
        if ($level && $level eq 'err') {
            main::LOGERR($msg);
        } elsif ($level && $level eq 'warn') {
            main::LOGWARN($msg);
        } elsif ($level && $level eq 'ok') {
            main::LOGOK($msg);
        } else {
            main::LOGINF($msg);
        }
    };
}

sub vlx_lb_log_end {
    my ($msg) = @_;
    return if !$vlx_lb_log_active;
    eval { main::LOGEND($msg || 'Finished'); };
    $vlx_lb_log_active = 0;
}

my $cgi          = CGI->new;
my $ajax         = $cgi->param('ajax') // '';
my $download     = $cgi->param('download') // '';
my $config_file  = '/opt/loxberry/config/plugins/vlx2mqtt/vlx2mqtt.cfg';
my $service_name = 'vlx2mqtt.service';
my $default_logfile = '/opt/loxberry/log/plugins/vlx2mqtt/vlx2mqtt.log';
my $css_version = '1050';

my %DEFAULTS = (
    'vlx2mqtt.klf_host'                    => 'VELUX-KLF.fritz.box',
    'vlx2mqtt.klf_pw'                      => 'KLF_WiFi_PASSWORT',
    'vlx2mqtt.mqtt_host'                   => '127.0.0.1',
    'vlx2mqtt.mqtt_port'                   => '1883',
    'vlx2mqtt.mqtt_user'                   => 'loxberry',
    'vlx2mqtt.mqtt_pw'                     => 'MQTT_PASSWORT',
    'vlx2mqtt.mqtt_tls'                    => '0',
    'vlx2mqtt.mqtt_tls_cafile'             => '',
    'vlx2mqtt.mqtt_tls_certfile'           => '',
    'vlx2mqtt.mqtt_tls_keyfile'            => '',
    'vlx2mqtt.mqtt_tls_insecure'           => '0',
    'vlx2mqtt.root_topic'                  => 'vlx2mqtt',
    'vlx2mqtt.initial_delay'               => '2.5',
    'vlx2mqtt.connect_timeout'             => '30.0',
    'vlx2mqtt.moving_timeout'              => '60.0',
    'vlx2mqtt.backoff_max'                 => '30.0',
    'vlx2mqtt.verbose'                     => '0',
    'vlx2mqtt.logfile'                     => $default_logfile,
    'vlx2mqtt.api_powercycle_enabled' => '0',
    'vlx2mqtt.recovery_notifications_enabled' => '0',
    'vlx2mqtt.external_recovery_enabled'   => '0',
    'vlx2mqtt.external_recovery_threshold' => '4',
    'vlx2mqtt.runtime_recovery_command_weight' => '2',
    'vlx2mqtt.runtime_recovery_rain_weight'    => '1',
    'vlx2mqtt.external_recovery_cooldown'  => '1800',
    'vlx2mqtt.external_recovery_grace'     => '120',
    'vlx2mqtt.external_recovery_topic'     => 'vlx2mqtt/recovery/powercycle_required',
    'vlx2mqtt.preventive_recovery_hours'   => '0',
    'vlx2mqtt.topic_identifier'            => 'name',
    'vlx2mqtt.rain_poll_interval'          => '300',
    'vlx2mqtt.rain_read_timeout'           => '15.0',
    'vlx2mqtt.rain_skip_during_recovery'   => '1',
    'vlx2mqtt.publish_rain_raw_limit'      => '0',
    'vlx2mqtt.event_monitor_interval'      => '60',
    'vlx2mqtt.event_stale_warn_seconds'    => '900',
    'vlx2mqtt.klf_reconnect_stale_seconds' => '3600',
    'vlx2mqtt.status_refresh_interval'     => '300',
    'vlx2mqtt.log_max_bytes'               => '5242880',
    'vlx2mqtt.log_backup_count'            => '5',
);

sub template_path {
    no strict 'vars';
    if (defined $lbptemplatedir && $lbptemplatedir && -e "$lbptemplatedir/index.html") {
        return "$lbptemplatedir/index.html";
    }
    return "$Bin/index.html";
}

sub vlx_trim {
    my ($v) = @_;
    $v = '' if !defined $v;
    $v =~ s/^\s+//;
    $v =~ s/\s+$//;
    # Single-line fields only: strip CR/LF/control chars everywhere
    # (prevents config-file injection via embedded newlines).
    $v =~ s/[\r\n\x00-\x1f\x7f]//g;
    return $v;
}

sub bool_param {
    my ($name) = @_;
    my $v = $cgi->param($name);
    return '0' if !defined $v;
    return '0' if $v =~ /^(?:0|false|no|off)$/i;
    return '1';
}

sub csrf_ok {
    # Same-origin check for state-changing requests: a browser-sent Origin
    # (preferred) or Referer must match this host. Absent headers = reject.
    my $host = $ENV{HTTP_HOST} // '';
    return 0 if $host eq '';
    for my $candidate (($ENV{HTTP_ORIGIN} // ''), ($ENV{HTTP_REFERER} // '')) {
        next if $candidate eq '';
        return ($candidate =~ m{^https?://\Q$host\E(?:[:/]|$)}) ? 1 : 0;
    }
    return 0;
}

sub request_is_post {
    return uc($ENV{REQUEST_METHOD} // '') eq 'POST';
}

sub json_out {
    my ($obj) = @_;
    print $cgi->header(-type => 'application/json', -charset => 'utf-8');
    print JSON->new->canonical(1)->encode($obj);
    exit;
}



sub ensure_daemon_log_file {
    my ($cfg) = @_;
    my $logfile = vlx_trim($cfg->{'vlx2mqtt.logfile'} || $default_logfile);

    # The log viewer expects a path below /opt/loxberry/log.
    # If a custom path points somewhere else, fall back to the plugin default.
    if ($logfile !~ m{^/opt/loxberry/log/plugins/vlx2mqtt/}
        || $logfile =~ m{(?:^|/)\.\.(?:/|$)}
        || $logfile =~ m{\\}) {
        $logfile = $default_logfile;
    }

    my ($logdir) = $logfile =~ m{^(.+)/[^/]+$};
    if ($logdir && !-d $logdir) {
        eval { make_path($logdir); };
    }

    if (!-e $logfile) {
        if (open my $fh, '>>:encoding(UTF-8)', $logfile) {
            print {$fh} scalar(localtime) . " <INFO> Logfile recreated by VLX2MQTT web frontend for Log Manager display.
";
            close $fh;
            chmod 0640, $logfile;
        }
    }

    return $logfile;
}

sub logfile_relative_to_logroot {
    my ($logfile) = @_;
    $logfile =~ s{^/opt/loxberry/log/}{};
    return $logfile;
}
my $cfg_load_failed = 0;

sub load_cfg_hash {
    my ($file) = @_;
    my %cfg = %DEFAULTS;
    my $cs;
    eval { $cs = Config::Simple->new($file); };
    if (($@ || !$cs) && -e $file) {
        # Existing file could not be parsed: flag it so the save handler
        # refuses to overwrite real settings with DEFAULTS placeholders.
        $cfg_load_failed = 1;
    }
    if (!$@ && $cs) {
        for my $key (keys %DEFAULTS) {
            my $val = eval { $cs->param($key) };
            $cfg{$key} = $val if defined $val;
        }
        # Preserve unknown/future keys (e.g. mqtt_tls_*) so saving in the UI
        # never silently drops hand-edited options.
        my @all_keys = eval { $cs->param() };
        for my $key (@all_keys) {
            next if !defined $key || exists $cfg{$key};
            my $val = eval { $cs->param($key) };
            $cfg{$key} = $val if defined $val;
        }
    }
    return \%cfg;
}


sub cfg_bool {
    my ($v) = @_;
    return 0 if !defined $v;
    return 1 if $v =~ /^(?:1|true|yes|on)$/i;
    return 0 if $v =~ /^(?:0|false|no|off)$/i;
    return $v ? 1 : 0;
}

my @CFG_ORDER = (
    '# KLF200',
    'vlx2mqtt.klf_host',
    'vlx2mqtt.klf_pw',

    '# MQTT',
    'vlx2mqtt.mqtt_host',
    'vlx2mqtt.mqtt_port',
    'vlx2mqtt.mqtt_user',
    'vlx2mqtt.mqtt_pw',
    'vlx2mqtt.mqtt_tls',
    'vlx2mqtt.mqtt_tls_cafile',
    'vlx2mqtt.mqtt_tls_certfile',
    'vlx2mqtt.mqtt_tls_keyfile',
    'vlx2mqtt.mqtt_tls_insecure',
    'vlx2mqtt.root_topic',

    '# Runtime',
    'vlx2mqtt.initial_delay',
    'vlx2mqtt.connect_timeout',
    'vlx2mqtt.moving_timeout',
    'vlx2mqtt.backoff_max',
    'vlx2mqtt.verbose',
    'vlx2mqtt.logfile',
    'vlx2mqtt.log_max_bytes',
    'vlx2mqtt.log_backup_count',
    'vlx2mqtt.topic_identifier',

    '# Rain / Event Monitor',
    'vlx2mqtt.rain_poll_interval',
    'vlx2mqtt.rain_read_timeout',
    'vlx2mqtt.rain_skip_during_recovery',
    'vlx2mqtt.publish_rain_raw_limit',
    'vlx2mqtt.event_monitor_interval',
    'vlx2mqtt.event_stale_warn_seconds',
    'vlx2mqtt.klf_reconnect_stale_seconds',
    'vlx2mqtt.status_refresh_interval',

    '# Recovery / Power-Cycle',
    'vlx2mqtt.api_powercycle_enabled',
    'vlx2mqtt.recovery_notifications_enabled',
    'vlx2mqtt.external_recovery_enabled',
    'vlx2mqtt.external_recovery_threshold',
    'vlx2mqtt.runtime_recovery_command_weight',
    'vlx2mqtt.runtime_recovery_rain_weight',
    'vlx2mqtt.external_recovery_cooldown',
    'vlx2mqtt.external_recovery_grace',
    'vlx2mqtt.external_recovery_topic',
    'vlx2mqtt.preventive_recovery_hours',
);

my %CFG_BOOL_KEYS = map { $_ => 1 } qw(
    vlx2mqtt.verbose
    vlx2mqtt.publish_rain_raw_limit
    vlx2mqtt.rain_skip_during_recovery
    vlx2mqtt.api_powercycle_enabled
    vlx2mqtt.recovery_notifications_enabled
    vlx2mqtt.external_recovery_enabled
    vlx2mqtt.mqtt_tls
    vlx2mqtt.mqtt_tls_insecure
);

sub save_cfg_hash {
    my ($file, $cfg) = @_;
    if ($file =~ m{^(.+)/[^/]+$}) {
        make_path($1) if !-d $1;
    }

    my %written;
    # Atomic write via temp file + rename (never truncate the only config).
    my $tmpfile = "$file.tmp.$$";
    open my $fh, '>:encoding(UTF-8)', $tmpfile or die "Cannot write config $tmpfile: $!";
    print {$fh} "[vlx2mqtt]\n\n";

    for my $entry (@CFG_ORDER) {
        if ($entry =~ /^#\s*(.*)$/) {
            print {$fh} "\n# $1\n";
            next;
        }
        next if !exists $cfg->{$entry};
        my $key = $entry;
        $key =~ s/^vlx2mqtt\.//;
        my $val = defined $cfg->{$entry} ? $cfg->{$entry} : '';
        $val =~ s/[\r\n\x00-\x1f\x7f]//g;
        $val = cfg_bool($val) ? 'true' : 'false' if $CFG_BOOL_KEYS{$entry};
        print {$fh} "$key = $val\n";
        $written{$entry} = 1;
    }

    my @extra = sort grep { !$written{$_} } keys %{$cfg};
    if (@extra) {
        print {$fh} "\n# Other\n";
        for my $entry (@extra) {
            my $key = $entry;
            $key =~ s/^vlx2mqtt\.//;
            my $val = defined $cfg->{$entry} ? $cfg->{$entry} : '';
            $val =~ s/[\r\n\x00-\x1f\x7f]//g;
            $val = cfg_bool($val) ? 'true' : 'false' if $CFG_BOOL_KEYS{$entry};
            print {$fh} "$key = $val\n";
        }
    }
    close $fh or do { my $e = $!; unlink $tmpfile; die "Cannot close config $tmpfile: $e" };
    chmod 0600, $tmpfile;
    rename($tmpfile, $file) or do { my $e = $!; unlink $tmpfile; die "Cannot replace config $file: $e" };
}

sub service_status {
    my $active = qx(systemctl is-active $service_name 2>/dev/null);
    chomp $active;
    $active ||= 'unknown';

    my $pid = qx(systemctl show -p MainPID --value $service_name 2>/dev/null);
    chomp $pid;
    $pid = '-' if !$pid || $pid eq '0';

    return ($active, $pid);
}

sub check_pin_if_supplied {
    my $pin = $cgi->param('secpin');
    return 0 if !defined $pin || $pin eq '';
    my $err = eval { LoxBerry::System::check_securepin($pin) };
    return $err ? 1 : 0;
}

sub run_service_action {
    my ($action) = @_;

    vlx_lb_log_start('service', "VLX2MQTT service action: $action");
    vlx_lb_log_msg('inf', "Requested systemd action: $action $service_name");

    my $rc = system("sudo systemctl $action $service_name >/dev/null 2>&1");
    my ($active, $pid) = service_status();

    if ($rc == 0) {
        vlx_lb_log_msg('ok', "systemctl $action finished successfully. state=$active pid=$pid");
    } else {
        vlx_lb_log_msg('err', "systemctl $action failed with rc=$rc. state=$active pid=$pid");
    }
    vlx_lb_log_end('Service action finished');

    return {
        error   => ($rc == 0 ? 0 : 1),
        action  => $action,
        state   => $active,
        pid     => $pid,
        message => ($rc == 0 ? 'ok' : "$action failed (rc=$rc)"),
    };
}
sub mqtt_tls_args {
    my ($cfg) = @_;
    return () if !cfg_bool($cfg->{'vlx2mqtt.mqtt_tls'});
    my @args;
    push @args, ('--tls-cafile', $cfg->{'vlx2mqtt.mqtt_tls_cafile'})
        if defined $cfg->{'vlx2mqtt.mqtt_tls_cafile'} && $cfg->{'vlx2mqtt.mqtt_tls_cafile'} ne '';
    push @args, ('--tlscert', $cfg->{'vlx2mqtt.mqtt_tls_certfile'})
        if defined $cfg->{'vlx2mqtt.mqtt_tls_certfile'} && $cfg->{'vlx2mqtt.mqtt_tls_certfile'} ne '';
    push @args, ('--tlskey', $cfg->{'vlx2mqtt.mqtt_tls_keyfile'})
        if defined $cfg->{'vlx2mqtt.mqtt_tls_keyfile'} && $cfg->{'vlx2mqtt.mqtt_tls_keyfile'} ne '';
    push @args, '--insecure' if cfg_bool($cfg->{'vlx2mqtt.mqtt_tls_insecure'});
    return @args;
}

sub mqtt_read_topic_once {
    my ($cfg, $topic) = @_;
    return (1, 'Invalid topic', undef) unless defined $topic && $topic ne '';

    my @cmd = (
        'mosquitto_sub',
        '-h', $cfg->{'vlx2mqtt.mqtt_host'},
        '-p', $cfg->{'vlx2mqtt.mqtt_port'},
        '-C', '1',
        '-W', '2',
        '-t', $topic
    );

    push @cmd, mqtt_tls_args($cfg);
    push @cmd, ('-u', $cfg->{'vlx2mqtt.mqtt_user'})
        if defined $cfg->{'vlx2mqtt.mqtt_user'} && $cfg->{'vlx2mqtt.mqtt_user'} ne '';
    push @cmd, ('-P', $cfg->{'vlx2mqtt.mqtt_pw'})
        if defined $cfg->{'vlx2mqtt.mqtt_pw'} && $cfg->{'vlx2mqtt.mqtt_pw'} ne '';

    my $pid = open my $fh, '-|', @cmd;
    if (!$pid) {
        return (1, 'Failed to execute mosquitto_sub', undef);
    }

    my $payload = <$fh>;
    close $fh;
    chomp $payload if defined $payload;

    return (1, 'No payload received', undef) if !defined $payload || $payload eq '';
    return (0, 'ok', $payload);
}


sub mqtt_cmd_base {
    my ($cfg) = @_;
    my @cmd = ('mosquitto_sub', '-h', $cfg->{'vlx2mqtt.mqtt_host'}, '-p', $cfg->{'vlx2mqtt.mqtt_port'});
    push @cmd, ('-u', $cfg->{'vlx2mqtt.mqtt_user'}) if defined $cfg->{'vlx2mqtt.mqtt_user'} && $cfg->{'vlx2mqtt.mqtt_user'} ne '';
    push @cmd, ('-P', $cfg->{'vlx2mqtt.mqtt_pw'}) if defined $cfg->{'vlx2mqtt.mqtt_pw'} && $cfg->{'vlx2mqtt.mqtt_pw'} ne '';
    push @cmd, mqtt_tls_args($cfg);
    return @cmd;
}

sub mqtt_read_retained_lines {
    my ($cfg, $topic) = @_;
    my @cmd = (mqtt_cmd_base($cfg), '-v', '-C', '250', '-W', '2', '-t', $topic);
    my $pid = open my $fh, '-|', @cmd;
    return () if !$pid;
    my @lines = <$fh>;
    close $fh;
    chomp @lines;
    return @lines;
}

sub xml_escape {
    my ($s) = @_;
    $s = '' if !defined $s;
    $s =~ s/&/&amp;/g;
    $s =~ s/</&lt;/g;
    $s =~ s/>/&gt;/g;
    $s =~ s/"/&quot;/g;
    $s =~ s/'/&apos;/g;
    return $s;
}

sub title_safe {
    my ($s) = @_;
    $s = '' if !defined $s;
    $s =~ s/[^A-Za-z0-9_\-]+/_/g;
    $s =~ s/^_+|_+$//g;
    return $s || 'Node';
}

sub loxberry_ip {
    my $ips = qx(hostname -I 2>/dev/null);
    chomp $ips;
    for my $ip (split /\s+/, $ips) {
        return $ip if $ip =~ /^\d+\.\d+\.\d+\.\d+$/ && $ip !~ /^127\./;
    }
    return '127.0.0.1';
}

sub export_host {
    my ($cfg) = @_;
    my $h = vlx_trim($cfg->{'vlx2mqtt.mqtt_host'} || '127.0.0.1');
    return loxberry_ip() if $h =~ /^(?:127\.0\.0\.1|localhost|::1)$/i;
    return $h;
}

sub read_nodes_from_mqtt {
    my ($cfg) = @_;
    my $root = vlx_trim($cfg->{'vlx2mqtt.root_topic'} || 'vlx2mqtt');
    my %nodes;
    my %rain;
    my @lines = mqtt_read_retained_lines($cfg, "$root/#");
    for my $l (@lines) {
        next unless $l =~ /^\Q$root\E\/(\S+)\s*(.*)$/;
        my ($path, $payload) = ($1, $2);
        if ($path =~ /^(\d+)\/name$/) {
            $nodes{$1}{id} = $1;
            $nodes{$1}{name} = $payload;
        } elsif ($path =~ /^(\d+)\/node_id$/) {
            $nodes{$1}{id} = $1;
        } elsif ($path =~ /^name_map\/(.+)$/) {
            my $name = $1;
            my $id = $payload;
            if ($id =~ /^\d+$/) {
                $nodes{$id}{id} = $id;
                $nodes{$id}{name} = $name;
            }
        } elsif ($path =~ /^(.+)\/rain$/) {
            $rain{$1} = 1;
        }
    }
    # No silent fabrication: if the broker/service delivered no node topics,
    # the export simply contains no per-node templates (the export README
    # tells the user that no nodes were detected).
    # Mirror the daemon's topic sanitizing (sanitize_topic_part) incl.
    # collision fallback to the numeric node_id, so export topics match
    # the topics the daemon actually publishes.
    my %san_counts;
    for my $nid (keys %nodes) {
        my $sn = ensure_utf8($nodes{$nid}{name} // '');
        $sn =~ s/^\s+//;
        $sn =~ s/\s+$//;
        $sn =~ s/ /_/g;
        # Mirror daemon sanitize_topic_part (Unicode isalnum), not ASCII-only:
        $sn =~ s/[^\p{L}\p{N}_\-]/_/g;
        $nodes{$nid}{san} = $sn;
        $san_counts{$sn}++ if $sn ne '';
    }
    my @out;
    for my $id (sort { $a <=> $b } keys %nodes) {
        my $name = $nodes{$id}{name} || "node_$id";
        my $sn = $nodes{$id}{san} // '';
        my $topic_id;
        if (($cfg->{'vlx2mqtt.topic_identifier'} || 'name') eq 'node_id') {
            $topic_id = $id;
        } elsif ($sn ne '' && ($san_counts{$sn} || 0) == 1) {
            $topic_id = $sn;
        } else {
            $topic_id = $id;
        }
        push @out, { id => $id, name => $name, topic_id => $topic_id, title => title_safe($name), rain => (($rain{$topic_id} || $rain{$name}) ? 1 : 0) };
    }
    return @out;
}

sub viu_cmd {
    my (%a) = @_;
    my $analog = $a{analog} ? 'true' : 'false';
    my $unit = xml_escape($a{unit} // '');
    return "\t<VirtualInUdpCmd Title=\"" . xml_escape($a{title}) . "\" Comment=\"\" Address=\"\" Check=\"" . xml_escape($a{check}) . "\" Signed=\"true\" Analog=\"$analog\" SourceValLow=\"0\" DestValLow=\"0\" SourceValHigh=\"100\" DestValHigh=\"100\" DefVal=\"0\" MinVal=\"-10000\" MaxVal=\"10000\" Unit=\"$unit\" HintText=\"\"/>\n";
}

sub build_viu_xml {
    my ($cfg) = @_;
    my $root = vlx_trim($cfg->{'vlx2mqtt.root_topic'} || 'vlx2mqtt');
    my $host = export_host($cfg);
    my @nodes = read_nodes_from_mqtt($cfg);
    my $x = "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<VirtualInUdp HintText=\"\" Title=\"VLX2MQTT\" Comment=\"Generated by VLX2MQTT LoxBerry plugin\" Address=\"" . xml_escape($host) . "\" Port=\"11883\">\n\t<Info templateType=\"1\" minVersion=\"17000331\"/>\n";
    $x .= viu_cmd(title=>'vlx2mqtt_status', check=>"MQTT:\\i$root/status=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'vlx2mqtt_status_detail', check=>"MQTT:\\i$root/status_detail=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'vlx2mqtt_status_live', check=>"MQTT:\\i$root/status_live=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'vlx2mqtt_service_status', check=>"MQTT:\\i$root/service_status=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'vlx2mqtt_status_code', check=>"MQTT:\\i$root/status_code=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'vlx2mqtt_status_detail_code', check=>"MQTT:\\i$root/status_detail_code=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'vlx2mqtt_status_live_code', check=>"MQTT:\\i$root/status_live_code=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'vlx2mqtt_service_status_code', check=>"MQTT:\\i$root/service_status_code=\\i\\v", analog=>1, unit=>'<v>');
    my $rec_topic = vlx_trim($cfg->{'vlx2mqtt.external_recovery_topic'} || "$root/recovery/powercycle_required");
    my $rec_code_topic = ($rec_topic =~ /_code$/) ? $rec_topic : "${rec_topic}_code";
    $x .= viu_cmd(title=>'Recovery_PowerCycleRequired', check=>"MQTT:\\i$rec_topic=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'Recovery_PowerCycleRequired_Code', check=>"MQTT:\\i$rec_code_topic=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'Recovery_Reason', check=>"MQTT:\\i$root/recovery/reason=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'API_PowerCycle_Active', check=>"MQTT:\\i$root/recovery/api_powercycle/active_code=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'API_PowerCycle_State', check=>"MQTT:\\i$root/recovery/api_powercycle/state=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'API_PowerCycle_State_Code', check=>"MQTT:\\i$root/recovery/api_powercycle/state_code=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'API_PowerCycle_LastCompleted', check=>"MQTT:\\i$root/recovery/api_powercycle/last_completed_at=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'API_PowerCycle_Count', check=>"MQTT:\\i$root/recovery/api_powercycle/completed_count=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'Recovery_FailureCount', check=>"MQTT:\\i$root/recovery/failure_count=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'Recovery_Reason_Code', check=>"MQTT:\\i$root/recovery/reason_code=\\i\\v", analog=>1, unit=>'<v>');
    $x .= viu_cmd(title=>'Recovery_State', check=>"MQTT:\\i$root/recovery/state=\\i\\v", analog=>0);
    $x .= viu_cmd(title=>'Recovery_State_Code', check=>"MQTT:\\i$root/recovery/state_code=\\i\\v", analog=>1, unit=>'<v>');
    for my $n (@nodes) {
        my $tid = $n->{topic_id};
        my $t = $n->{title};
        $x .= viu_cmd(title=>"${t}_Position", check=>"MQTT:\\i$root/$tid/position=\\i\\v", analog=>1, unit=>'<v>%');
        $x .= viu_cmd(title=>"${t}_Moving", check=>"MQTT:\\i$root/$tid/moving=\\i\\v", analog=>0);
        if ($n->{rain}) {
            $x .= viu_cmd(title=>"${t}_Rain", check=>"MQTT:\\i$root/$tid/rain=\\i\\v", analog=>0);
            $x .= viu_cmd(title=>"${t}_Rain_Code", check=>"MQTT:\\i$root/$tid/rain_code=\\i\\v", analog=>1, unit=>'<v>');
        }
    }
    $x .= "</VirtualInUdp>\n";
    return $x;
}

sub vo_cmd {
    my (%a) = @_;
    my $analog = $a{analog} ? 'true' : 'false';
    my $extra = $a{analog} ? ' SourceValLow="0" DestValLow="0" SourceValHigh="100" DestValHigh="100"' : '';
    return "\t<VirtualOutCmd Title=\"" . xml_escape($a{title}) . "\" Comment=\"\" CmdOnMethod=\"GET\" CmdOffMethod=\"GET\" CmdOn=\"" . xml_escape($a{on}) . "\" CmdOnHTTP=\"\" CmdOnPost=\"\" CmdOff=\"" . xml_escape($a{off} // '') . "\" CmdOffHTTP=\"\" CmdOffPost=\"\" CmdAnswer=\"\" Analog=\"$analog\" Repeat=\"0\" RepeatRate=\"0\"$extra HintText=\"\"/>\n";
}

sub build_vo_xml {
    my ($cfg) = @_;
    my $root = vlx_trim($cfg->{'vlx2mqtt.root_topic'} || 'vlx2mqtt');
    my $host = export_host($cfg);
    my @nodes = read_nodes_from_mqtt($cfg);
    my $x = "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<VirtualOut HintText=\"\" Title=\"VLX2MQTT\" Comment=\"Generated by VLX2MQTT LoxBerry plugin\" Address=\"/dev/udp/" . xml_escape($host) . "/11884\" CmdInit=\"\" CloseAfterSend=\"true\" CmdSep=\";\">\n\t<Info templateType=\"3\" minVersion=\"17000331\"/>\n";
    for my $n (@nodes) {
        my $tid = $n->{topic_id};
        my $t = $n->{title};
        $x .= vo_cmd(title=>"${t}UP", on=>"publish $root/$tid/set UP", off=>"publish $root/$tid/set STOP");
        $x .= vo_cmd(title=>"${t}DOWN", on=>"publish $root/$tid/set DOWN", off=>"publish $root/$tid/set STOP");
        $x .= vo_cmd(title=>"${t}STOP", on=>"publish $root/$tid/set STOP", off=>'');
        $x .= vo_cmd(title=>"${t}SET", on=>"publish $root/$tid/set <v>", off=>'', analog=>1);
    }
    $x .= "</VirtualOut>\n";
    return $x;
}

sub build_export_readme {
    my ($cfg) = @_;
    my $root = vlx_trim($cfg->{'vlx2mqtt.root_topic'} || 'vlx2mqtt');
    my $host = export_host($cfg);
    my $tid = $cfg->{'vlx2mqtt.topic_identifier'} || 'name';
    my @nodes = read_nodes_from_mqtt($cfg);
    my @lines;
    push @lines, lang('UI.EXPORT_README_TITLE', 'VLX2MQTT Loxone Config Export');
    push @lines, '==============================';
    push @lines, '';
    push @lines, sprintf(lang('UI.EXPORT_README_HOST', 'Export host: %s'), $host);
    push @lines, sprintf(lang('UI.EXPORT_README_ROOT', 'Root topic:  %s'), $root);
    push @lines, sprintf(lang('UI.EXPORT_README_IDENTIFIER', 'Identifier:  %s'), $tid);
    push @lines, '';
    push @lines, lang('UI.EXPORT_README_FILES', 'Included files:');
    push @lines, lang('UI.EXPORT_README_FILE_VIU', '- VIU_VLX2MQTT.xml: Virtual UDP Input template for values from the MQTT gateway.');
    push @lines, lang('UI.EXPORT_README_FILE_VO', '- VO_VLX2MQTT.xml: Virtual Output template for commands to the MQTT gateway.');
    push @lines, '';
    push @lines, lang('UI.EXPORT_README_CODE_HINT', 'Use the *_code topics for status values in Loxone wherever possible.');
    push @lines, '';
    push @lines, lang('UI.EXPORT_README_NODES', 'Detected nodes:');
    if (@nodes) {
        push @lines, map { sprintf(lang('UI.EXPORT_README_NODE', '- %s (node_id=%s, topic_id=%s)'), $_->{name}, $_->{id}, $_->{topic_id}) } @nodes;
    } else {
        push @lines, lang('UI.EXPORT_README_NO_NODES', 'none detected - is the vlx2mqtt service running and connected to the MQTT broker?');
    }
    push @lines, '';
    push @lines, lang('UI.EXPORT_README_CODES_HEADER', 'Status code overview:');
    push @lines, lang('UI.EXPORT_README_CODE_STATUS', '- status_code: ok=1, error/stopped=0');
    push @lines, lang('UI.EXPORT_README_CODE_DETAIL', '- status_detail_code/status_live_code: klf_connected=1, klf_connecting=2, klf_disconnected=3, klf_unreachable=4, klf_connection_refused=5, klf_auth_failed=6, klf_error=7, starting=8, unknown=99 (detail may also be service_running=1, service_starting=2, service_stopped/service_stopping/service_lost/service_error=0)');
    push @lines, lang('UI.EXPORT_README_CODE_SERVICE', '- service_status_code: running=1, starting=2, stopped/stopping/lost/error=0, unknown=99');
    push @lines, lang('UI.EXPORT_README_CODE_POWER', '- recovery/powercycle_required_code: 0=no power-cycle required, 1=power-cycle required');
    push @lines, lang('UI.EXPORT_README_CODE_STATE', '- recovery/state_code: idle=0, requested=1, waiting=2');
    push @lines, lang('UI.EXPORT_README_CODE_RAIN', '- <node>/rain_code: 0=no rain, 1=rain');
    push @lines, '';
    push @lines, lang('UI.EXPORT_README_IMPORT', 'Import VIU_VLX2MQTT.xml as Virtual UDP Inputs and VO_VLX2MQTT.xml as Virtual Outputs.');
    return join("\n", @lines) . "\n";
}


sub crc32_bytes {
    my ($data) = @_;
    my $crc = 0xFFFFFFFF;
    foreach my $byte (unpack('C*', $data)) {
        $crc ^= $byte;
        for (1..8) {
            if ($crc & 1) {
                $crc = (($crc >> 1) ^ 0xEDB88320) & 0xFFFFFFFF;
            } else {
                $crc = ($crc >> 1) & 0xFFFFFFFF;
            }
        }
    }
    return ($crc ^ 0xFFFFFFFF) & 0xFFFFFFFF;
}

sub dos_time_date {
    my ($sec, $min, $hour, $mday, $mon, $year) = localtime(time);
    my $dostime = (($hour & 0x1F) << 11) | (($min & 0x3F) << 5) | int(($sec & 0x3F) / 2);
    my $dosdate = ((($year + 1900 - 1980) & 0x7F) << 9) | ((($mon + 1) & 0x0F) << 5) | ($mday & 0x1F);
    return ($dostime, $dosdate);
}

sub build_zip_store {
    my (%files) = @_;
    my $zip = '';
    my $central = '';
    my ($dostime, $dosdate) = dos_time_date();
    my $offset = 0;
    my $count = 0;
    for my $name (sort keys %files) {
        my $data = Encode::encode('UTF-8', $files{$name});
        my $crc = crc32_bytes($data);
        my $size = length($data);
        my $nlen = length($name);
        my $local = pack('VvvvvvVVVvv', 0x04034b50, 20, 0, 0, $dostime, $dosdate, $crc, $size, $size, $nlen, 0) . $name . $data;
        $zip .= $local;
        $central .= pack('VvvvvvvVVVvvvvvVV', 0x02014b50, 20, 20, 0, 0, $dostime, $dosdate, $crc, $size, $size, $nlen, 0, 0, 0, 0, 0, $offset) . $name;
        $offset += length($local);
        $count++;
    }
    my $cd_offset = length($zip);
    my $cd_size = length($central);
    $zip .= $central;
    $zip .= pack('VvvvvVVv', 0x06054b50, 0, 0, $count, $count, $cd_size, $cd_offset, 0);
    return $zip;
}

sub send_download {
    my ($filename, $ctype, $content) = @_;
    print $cgi->header(-type => $ctype, -attachment => $filename, -charset => 'utf-8');
    print $content;
    exit;
}

sub send_zip_download {
    my ($cfg) = @_;
    my %files = (
        'VIU_VLX2MQTT.xml' => build_viu_xml($cfg),
        'VO_VLX2MQTT.xml' => build_vo_xml($cfg),
        'README_Loxone_Export.txt' => build_export_readme($cfg),
    );
    my $data = build_zip_store(%files);
    print $cgi->header(-type => 'application/zip', -attachment => 'VLX2MQTT_Loxone_Templates.zip');
    binmode STDOUT;
    print $data;
    exit;
}

sub ensure_utf8 {
    my ($s) = @_;
    return '' if !defined $s;
    return $s if utf8::is_utf8($s);

    my $decoded = eval { decode('UTF-8', $s, FB_CROAK) };
    return defined $decoded ? $decoded : $s;
}

sub maybe_unmangle {
    my ($s) = @_;
    return '' if !defined $s;

    $s = ensure_utf8($s);

    # Repariert typische Mojibake-Muster wie Ã„ / Ã¼ / â€“
    return $s unless $s =~ /(?:Ã.|Â.|â..)/;

    my $fixed = eval { decode('UTF-8', encode('latin1', $s), FB_CROAK) };
    return defined $fixed ? $fixed : $s;
}

sub validate_config {
    my ($cfg) = @_;

    for my $required (qw(vlx2mqtt.klf_host vlx2mqtt.mqtt_host vlx2mqtt.root_topic)) {
        return 'CFG.REQUIRED_FIELD'
            if !defined $cfg->{$required} || vlx_trim($cfg->{$required}) eq '';
    }

    for my $hostkey (qw(vlx2mqtt.klf_host vlx2mqtt.mqtt_host)) {
        my $h = $cfg->{$hostkey};
        return 'CFG.INVALID_HOST'
            if length($h) > 253 || $h !~ /^[A-Za-z0-9.\-:]+$/;
    }

    for my $strkey (qw(vlx2mqtt.klf_pw vlx2mqtt.mqtt_user vlx2mqtt.mqtt_pw)) {
        return 'CFG.INVALID_HOST'
            if defined $cfg->{$strkey} && length($cfg->{$strkey}) > 200;
    }

    return 'CFG.INVALID_ROOT_TOPIC'
        unless $cfg->{'vlx2mqtt.root_topic'} =~ /^[A-Za-z0-9_\-]+(?:\/[A-Za-z0-9_\-]+)*$/
            && length($cfg->{'vlx2mqtt.root_topic'}) <= 200;

    my $logfile = $cfg->{'vlx2mqtt.logfile'} // '';
    return 'CFG.INVALID_LOGFILE'
        if $logfile !~ m{^/opt/loxberry/log/plugins/vlx2mqtt/[A-Za-z0-9_\-./]+\.log$}
            || $logfile =~ m{(?:^|/)\.\.(?:/|$)};

    my $rectopic = $cfg->{'vlx2mqtt.external_recovery_topic'} // '';
    return 'CFG.INVALID_TOPIC'
        if $rectopic ne '' && ($rectopic !~ /^[A-Za-z0-9_\-]+(?:\/[A-Za-z0-9_\-]+)*$/ || length($rectopic) > 200);

    return 'CFG.INVALID_MQTT_PORT'
        unless $cfg->{'vlx2mqtt.mqtt_port'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.mqtt_port'} >= 1
            && $cfg->{'vlx2mqtt.mqtt_port'} <= 65535;

    return 'CFG.INVALID_INITIAL_DELAY'
        unless $cfg->{'vlx2mqtt.initial_delay'} =~ /^\d+(?:\.\d+)?$/;

    return 'CFG.INVALID_CONNECT_TIMEOUT'
        unless $cfg->{'vlx2mqtt.connect_timeout'} =~ /^\d+(?:\.\d+)?$/;

    return 'CFG.INVALID_MOVING_TIMEOUT'
        unless $cfg->{'vlx2mqtt.moving_timeout'} =~ /^\d+(?:\.\d+)?$/;

    return 'CFG.INVALID_BACKOFF_MAX'
        unless $cfg->{'vlx2mqtt.backoff_max'} =~ /^\d+(?:\.\d+)?$/;

    return 'CFG.INVALID_RAIN_POLL_INTERVAL'
        unless $cfg->{'vlx2mqtt.rain_poll_interval'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.rain_poll_interval'} >= 60;

    return 'CFG.INVALID_RAIN_READ_TIMEOUT'
        unless $cfg->{'vlx2mqtt.rain_read_timeout'} =~ /^\d+(?:\.\d+)?$/
            && $cfg->{'vlx2mqtt.rain_read_timeout'} >= 1;
    return 'CFG.INVALID_EVENT_MONITOR_INTERVAL'
        unless $cfg->{'vlx2mqtt.event_monitor_interval'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.event_monitor_interval'} >= 30;
    return 'CFG.INVALID_EVENT_STALE_WARN_SECONDS'
        unless $cfg->{'vlx2mqtt.event_stale_warn_seconds'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.event_stale_warn_seconds'} >= 60;

    return 'CFG.INVALID_RECOVERY_THRESHOLD'
        unless $cfg->{'vlx2mqtt.external_recovery_threshold'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.external_recovery_threshold'} >= 1;

    return 'CFG.INVALID_RUNTIME_RECOVERY_COMMAND_WEIGHT'
        unless $cfg->{'vlx2mqtt.runtime_recovery_command_weight'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.runtime_recovery_command_weight'} >= 1;

    return 'CFG.INVALID_RUNTIME_RECOVERY_RAIN_WEIGHT'
        unless $cfg->{'vlx2mqtt.runtime_recovery_rain_weight'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.runtime_recovery_rain_weight'} >= 1;

    return 'CFG.INVALID_RECOVERY_COOLDOWN'
        unless $cfg->{'vlx2mqtt.external_recovery_cooldown'} =~ /^\d+(?:\.\d+)?$/;

    return 'CFG.INVALID_RECOVERY_GRACE'
        unless $cfg->{'vlx2mqtt.external_recovery_grace'} =~ /^\d+(?:\.\d+)?$/;

    return 'CFG.INVALID_PREVENTIVE_RECOVERY'
        unless $cfg->{'vlx2mqtt.preventive_recovery_hours'} =~ /^\d+(?:\.\d+)?$/;

    return 'CFG.INVALID_TOPIC_IDENTIFIER'
        unless ($cfg->{'vlx2mqtt.topic_identifier'} || '') =~ /^(?:name|node_id)$/;

    return 'CFG.INVALID_RECONNECT_STALE'
        unless defined $cfg->{'vlx2mqtt.klf_reconnect_stale_seconds'}
            && $cfg->{'vlx2mqtt.klf_reconnect_stale_seconds'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.klf_reconnect_stale_seconds'} <= 604800;

    return 'CFG.INVALID_STATUS_REFRESH'
        unless defined $cfg->{'vlx2mqtt.status_refresh_interval'}
            && $cfg->{'vlx2mqtt.status_refresh_interval'} =~ /^\d+$/
            && $cfg->{'vlx2mqtt.status_refresh_interval'} <= 86400;

    # Upper bounds so typos cannot create absurd waits/weights.
    return 'CFG.INVALID_INITIAL_DELAY' if $cfg->{'vlx2mqtt.initial_delay'} > 3600;
    return 'CFG.INVALID_CONNECT_TIMEOUT' if $cfg->{'vlx2mqtt.connect_timeout'} > 600;
    return 'CFG.INVALID_MOVING_TIMEOUT' if $cfg->{'vlx2mqtt.moving_timeout'} > 3600;
    return 'CFG.INVALID_BACKOFF_MAX' if $cfg->{'vlx2mqtt.backoff_max'} > 3600;
    return 'CFG.INVALID_RAIN_POLL_INTERVAL' if $cfg->{'vlx2mqtt.rain_poll_interval'} > 86400;
    return 'CFG.INVALID_RAIN_READ_TIMEOUT' if $cfg->{'vlx2mqtt.rain_read_timeout'} > 600;
    return 'CFG.INVALID_EVENT_MONITOR_INTERVAL' if $cfg->{'vlx2mqtt.event_monitor_interval'} > 86400;
    return 'CFG.INVALID_EVENT_STALE_WARN_SECONDS' if $cfg->{'vlx2mqtt.event_stale_warn_seconds'} > 604800;
    return 'CFG.INVALID_RECOVERY_THRESHOLD' if $cfg->{'vlx2mqtt.external_recovery_threshold'} > 1000;
    return 'CFG.INVALID_RUNTIME_RECOVERY_COMMAND_WEIGHT' if $cfg->{'vlx2mqtt.runtime_recovery_command_weight'} > 100;
    return 'CFG.INVALID_RUNTIME_RECOVERY_RAIN_WEIGHT' if $cfg->{'vlx2mqtt.runtime_recovery_rain_weight'} > 100;
    return 'CFG.INVALID_RECOVERY_COOLDOWN' if $cfg->{'vlx2mqtt.external_recovery_cooldown'} > 604800;
    return 'CFG.INVALID_RECOVERY_GRACE' if $cfg->{'vlx2mqtt.external_recovery_grace'} > 86400;
    return 'CFG.INVALID_PREVENTIVE_RECOVERY' if $cfg->{'vlx2mqtt.preventive_recovery_hours'} > 8760;

    return undef;
}

my $template = HTML::Template->new(
    filename           => template_path(),
    global_vars        => 1,
    loop_context_vars  => 1,
    die_on_bad_params  => 0,
    utf8               => 1,
);

# Wichtig: Sprache NICHT direkt von readlanguage() ins Template schreiben lassen,
# sondern zuerst als Hash holen, ggf. reparieren, und erst dann param() setzen.
my %L = eval { LoxBerry::System::readlanguage('language.ini') };
for my $key (keys %L) {
    $L{$key} = maybe_unmangle($L{$key});
}
$template->param(%L);

sub lang {
    my ($key, $fallback) = @_;
    my $val = exists $L{$key} && defined $L{$key} && $L{$key} ne ''
        ? $L{$key}
        : ($fallback // $key);
    return maybe_unmangle($val);
}


sub vlx_decode_loxberry_html {
    my ($html) = @_;
    return '' if !defined $html;

    # If Perl already treats the string as decoded text, do not touch it.
    return $html if utf8::is_utf8($html);

    # LoxBerry v3 may return UTF-8 bytes without Perl's UTF-8 flag.
    my $decoded = eval { decode('UTF-8', $html, FB_CROAK) };
    return $decoded if !$@ && defined $decoded;

    # Fallback: return unchanged.
    return $html;
}

sub _vlx_log_size {
    my ($bytes) = @_;
    return '0 B' if !defined $bytes;
    return sprintf('%d B', $bytes) if $bytes < 1024;
    return sprintf('%.1f KB', $bytes / 1024) if $bytes < 1024 * 1024;
    return sprintf('%.1f MB', $bytes / (1024 * 1024));
}

sub _vlx_url_escape {
    my ($s) = @_;
    my $esc = eval {
        require URI::Escape;
        URI::Escape::uri_escape($s);
    };
    return $esc if defined $esc && !$@;
    $s =~ s/([^A-Za-z0-9._-])/sprintf('%%%02X', ord($1))/ge;
    return $s;
}

sub plugin_log_files_html {
    my ($cfg) = @_;
    my $no_files = '<p class="vlx-muted">' . xml_escape(lang('UI.NO_LOG_FILES', 'No log files found.')) . '</p>';
    my $logfile = ensure_daemon_log_file($cfg);
    my ($logdir) = $logfile =~ m{^(.+)/[^/]+$};
    return $no_files if !$logdir || !-d $logdir;

    opendir(my $dh, $logdir) or return $no_files;
    my @names = grep { -f "$logdir/$_" && !-l "$logdir/$_" && (/^vlx2mqtt\.log(?:\.\d+)?$/ || /\.log$/) } readdir($dh);
    closedir($dh);
    return $no_files if !@names;

    my ($rel_dir) = logfile_relative_to_logroot($logdir);
    my %rank;
    $rank{'vlx2mqtt.log'} = 0;
    for my $n (@names) {
        $rank{$n} = (10 + $1) if $n =~ /^vlx2mqtt\.log\.(\d+)$/;
        $rank{$n} = 100 if !exists $rank{$n};
    }
    @names = sort { ($rank{$a} <=> $rank{$b}) || ((stat("$logdir/$b"))[9] || 0) <=> ((stat("$logdir/$a"))[9] || 0) } @names;

    # Rendered like a LoxBerry Log Manager package section
    # (lb-collapsible + lb-table with status/message/time/open/size columns).
    my $html = '';
    $html .= "<details class=\"lb-collapsible\" id=\"coll_package_vlx2mqtt\" open>\n";
    $html .= "\t<summary class=\"lb-section-title\" id=\"package_vlx2mqtt\">VLX2MQTT <span style=\"font-size:80%;\">" . xml_escape(lang('UI.PLUGIN_LOG_TAG', '(Plugin Log)')) . "</span></summary>\n";
    $html .= "\t<h4>" . xml_escape(lang('UI.DAEMON_LOG_FILES', 'Daemon log files')) . "</h4>\n";
    $html .= "\t<div class=\"lb-table-scroll\">\n";
    $html .= "\t<table class=\"lb-table\">\n";
    for my $name (@names) {
        my $path = "$logdir/$name";
        my $size = _vlx_log_size(-s $path);
        my $mtime = strftime("%d.%m.%Y %H:%M:%S", localtime((stat($path))[9] || time));
        my $href = "/admin/system/tools/logfile.cgi?logfile=" . _vlx_url_escape("$rel_dir/$name") . "&header=html&format=template";
        my $label = xml_escape($name);
        $label .= ' (' . xml_escape(lang('UI.CURRENT_LOG', 'current')) . ')' if $name eq 'vlx2mqtt.log';
        $html .= "\t\t<tr>\n";
        $html .= "\t\t\t<td style='text-align:center; background-color:#FFFFFF; width:80px; text-shadow: none;'></td>\n";
        $html .= "\t\t\t<td>$label</td>\n";
        $html .= "\t\t\t<td>" . xml_escape($mtime) . "</td>\n";
        $html .= "\t\t\t<td><a data-role='button' href='" . xml_escape($href) . "' target='_blank' rel='noopener' data-inline='true' data-mini='true' data-icon='action'>"
            . xml_escape(lang('UI.OPEN_LOG', 'Open')) . "</a></td>\n";
        $html .= "\t\t\t<td>" . xml_escape($size) . "</td>\n";
        $html .= "\t\t</tr>\n";
    }
    $html .= "\t</table>\n\t</div>\n</details>\n";
    return $html;
}

sub vlx_show_lx_logs_page {
    my ($cfg) = @_;
    our $htmlhead;
    my $title        = lang('UI.SHOW_LOXBERRY_LOGS', 'Plugin logs');
    my $plugintitle  = 'VLX2MQTT ' . $title;
    my $helplink     = 'https://github.com/5iggi/vlx2mqtt/blob/main/docs/README.md';
    my $helptemplate = 'help.html';
    $htmlhead = '' if !defined $htmlhead;
    $htmlhead .= qq{<link rel="stylesheet" href="/plugins/vlx2mqtt/css/vlx2mqtt.css?v=$css_version">\n};
    LoxBerry::Web::lbheader($plugintitle, $helplink, $helptemplate);
    print qq{<div class="vlx-page">};
    print qq{<div class="vlx-actions vlx-log-nav"><a class="vlx-button" href="index.cgi" data-role="none"><span class="pi pi-arrow-left" aria-hidden="true"></span> } . xml_escape(lang('UI.BACK', 'Back')) . qq{</a></div>};
    print qq{<div class="vlx-card vlx-log-card"><h2>} . xml_escape($title) . qq{</h2>};
    print qq{<p class="vlx-muted">} . xml_escape(lang('UI.PLUGIN_LOGS_NOTE', 'Only logs of this plugin: the daemon log files (incl. rotated backups).')) . qq{</p>};
    print plugin_log_files_html($cfg);
    print qq{</div></div>};
    LoxBerry::Web::lbfooter();
}

my $cfg = load_cfg_hash($config_file);
# Deliberately do not create the config file on a plain page load (GET):
# defaults are used in-memory and the file is created by postinstall or on save.

if ($cgi->param('showlog')) {
    my $showlog = vlx_trim($cgi->param('showlog') // 'sessions');
    if ($showlog eq 'daemon') {
        my $logfile = ensure_daemon_log_file($cfg);
        my $rel_logfile = logfile_relative_to_logroot($logfile);
        # No Admin-UI log just because the user opens a log file.
        # No only=once here, so the LoxBerry Log Viewer auto-scroll remains active.
        print $cgi->redirect("/admin/system/tools/logfile.cgi?logfile=" . _vlx_url_escape($rel_logfile) . "&header=html&format=template");
        exit;
    }
    vlx_show_lx_logs_page($cfg);
    exit;
}
my $notice = '';
my $notice_class = 'notice-info';
my $notice_visible = 0;
my $doc_link = 'https://github.com/5iggi/vlx2mqtt/blob/main/docs/README.md';

if ($download) {
    if (check_pin_if_supplied()) {
        json_out({ error => 1, message => 'Invalid PIN' });
    }
    if (!csrf_ok()) {
        json_out({ error => 1, message => 'CSRF check failed' });
    }
    if ($download eq 'loxone_viu') {
        send_download('VIU_VLX2MQTT.xml', 'application/xml', build_viu_xml($cfg));
    } elsif ($download eq 'loxone_vo') {
        send_download('VO_VLX2MQTT.xml', 'application/xml', build_vo_xml($cfg));
    } elsif ($download eq 'loxone_readme') {
        send_download('README_Loxone_Export.txt', 'text/plain', build_export_readme($cfg));
    } elsif ($download eq 'loxone_zip') {
        send_zip_download($cfg);
    } else {
        json_out({ error => 1, message => 'Unknown download' });
    }
}

if ($ajax) {
    if (check_pin_if_supplied()) {
        json_out({ error => 1, message => 'Invalid PIN' });
    }
    if (!request_is_post() || !csrf_ok()) {
        json_out({ error => 1, message => 'CSRF check failed' });
    }

    if ($ajax eq 'statusvlx') {
        my ($active, $pid) = service_status();
        my $root_topic_vlx = vlx_trim($cfg->{'vlx2mqtt.root_topic'} || 'vlx2mqtt');
        my $state_topic = $root_topic_vlx . '/status_live';
        my ($err, $msg, $payload) = mqtt_read_topic_once($cfg, $state_topic);
        my $klf_status = $err ? 'unknown' : $payload;

        # Cross-check transient/stale retained values: a single lost publish
        # can leave status_live stuck at klf_connecting although the daemon
        # is connected already (its log then says klf_connected). Prefer
        # status_detail, then a fresh health topic, as secondary sources.
        if ($err || !defined $klf_status || $klf_status eq 'klf_connecting' || $klf_status eq 'starting') {
            my ($e2, $m2, $detail) = mqtt_read_topic_once($cfg, $root_topic_vlx . '/status_detail');
            if (!$e2 && defined $detail && $detail eq 'klf_connected') {
                $klf_status = 'klf_connected';
            } else {
                my ($e3, $m3, $health_json) = mqtt_read_topic_once($cfg, $root_topic_vlx . '/health');
                if (!$e3 && defined $health_json && $health_json ne '') {
                    my $h = eval { JSON->new->decode($health_json) };
                    if ($h && ref $h eq 'HASH' && $h->{klf_state}
                        && $h->{klf_state} ne 'klf_connecting' && $h->{klf_state} ne 'starting') {
                        my $fresh = 0;
                        my $hts = $h->{ts} || $h->{last_klf_ok_ts} || '';
                        if ($hts =~ /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})/) {
                            my $epoch = eval { timegm($6, $5, $4, $3, $2 - 1, $1) };
                            $fresh = ($epoch && (time() - $epoch) >= 0 && (time() - $epoch) <= 180) ? 1 : 0;
                        }
                        $klf_status = $h->{klf_state} if $fresh;
                    }
                }
            }
        }

        json_out({
            error      => 0,
            pid        => $pid,
            state      => $active,
            message    => ($active eq 'active' ? 'OK' : $active),
            klf_status => $klf_status,
        });
    }
    elsif ($ajax eq 'restartvlx') {
        json_out(run_service_action('restart'));
    }
    elsif ($ajax eq 'stopvlx') {
        json_out(run_service_action('stop'));
    }
    elsif ($ajax eq 'gettopic') {
        my $topic = vlx_trim($cgi->param('topic') // '');
        my $root = vlx_trim($cfg->{'vlx2mqtt.root_topic'} || 'vlx2mqtt');
        if ($topic eq '' || $topic =~ /[+#]/ || $topic =~ m{^\$SYS}
            || !($topic eq $root || substr($topic, 0, length($root) + 1) eq "$root/")) {
            json_out({ error => 1, topic => $topic, payload => undef, message => 'Topic outside root topic not allowed' });
        }
        my ($err, $msg, $payload) = mqtt_read_topic_once($cfg, $topic);

        json_out({
            error   => $err,
            topic   => $topic,
            payload => $payload,
            message => $msg,
        });
    }
    else {
        json_out({ error => 1, message => 'Unknown ajax action' });
    }
}

if ($cgi->param('save') && request_is_post() && csrf_ok() && !check_pin_if_supplied() && !$cfg_load_failed) {
    my %newcfg = %{$cfg};

    $newcfg{'vlx2mqtt.klf_host'} = vlx_trim($cgi->param('klf_host'));
    $newcfg{'vlx2mqtt.klf_pw'} = vlx_trim($cgi->param('klf_pw'));
    $newcfg{'vlx2mqtt.mqtt_host'} = vlx_trim($cgi->param('mqtt_host'));
    $newcfg{'vlx2mqtt.mqtt_port'} = vlx_trim($cgi->param('mqtt_port'));
    $newcfg{'vlx2mqtt.mqtt_user'} = vlx_trim($cgi->param('mqtt_user'));
    $newcfg{'vlx2mqtt.mqtt_pw'} = vlx_trim($cgi->param('mqtt_pw'));
    $newcfg{'vlx2mqtt.root_topic'} = vlx_trim($cgi->param('root_topic'));
    $newcfg{'vlx2mqtt.initial_delay'} = vlx_trim($cgi->param('initial_delay'));
    $newcfg{'vlx2mqtt.connect_timeout'} = vlx_trim($cgi->param('connect_timeout'));
    $newcfg{'vlx2mqtt.moving_timeout'} = vlx_trim($cgi->param('moving_timeout'));
    $newcfg{'vlx2mqtt.backoff_max'} = vlx_trim($cgi->param('backoff_max'));
    $newcfg{'vlx2mqtt.verbose'} = bool_param('debug_verbose');
    $newcfg{'vlx2mqtt.logfile'} = vlx_trim($cgi->param('logfile')) || $default_logfile;
    $newcfg{'vlx2mqtt.topic_identifier'} = vlx_trim($cgi->param('topic_identifier')) || 'name';
    $newcfg{'vlx2mqtt.rain_poll_interval'} = vlx_trim($cgi->param('rain_poll_interval'));
    $newcfg{'vlx2mqtt.rain_read_timeout'} = vlx_trim($cgi->param('rain_read_timeout')) || '15.0';
    $newcfg{'vlx2mqtt.rain_skip_during_recovery'} = bool_param('rain_skip_during_recovery');
    $newcfg{'vlx2mqtt.publish_rain_raw_limit'} = bool_param('publish_rain_raw_limit');
    $newcfg{'vlx2mqtt.event_monitor_interval'} = vlx_trim($cgi->param('event_monitor_interval'));
    $newcfg{'vlx2mqtt.event_stale_warn_seconds'} = vlx_trim($cgi->param('event_stale_warn_seconds'));
    $newcfg{'vlx2mqtt.status_refresh_interval'} = vlx_trim($cgi->param('status_refresh_interval')) || '300';
    $newcfg{'vlx2mqtt.api_powercycle_enabled'} = bool_param('api_powercycle_enabled');
    $newcfg{'vlx2mqtt.recovery_notifications_enabled'} = bool_param('recovery_notifications_enabled');
    $newcfg{'vlx2mqtt.external_recovery_enabled'} = bool_param('external_recovery_enabled');
    $newcfg{'vlx2mqtt.external_recovery_threshold'} = vlx_trim($cgi->param('external_recovery_threshold'));
    $newcfg{'vlx2mqtt.runtime_recovery_command_weight'} = vlx_trim($cgi->param('runtime_recovery_command_weight')) || '2';
    $newcfg{'vlx2mqtt.runtime_recovery_rain_weight'} = vlx_trim($cgi->param('runtime_recovery_rain_weight')) || '1';
    $newcfg{'vlx2mqtt.external_recovery_cooldown'} = vlx_trim($cgi->param('external_recovery_cooldown'));
    $newcfg{'vlx2mqtt.external_recovery_grace'} = vlx_trim($cgi->param('external_recovery_grace'));
    # Recovery topic is no longer editable in the frontend. Preserve an existing
    # custom value and only fall back to the default if nothing exists yet.
    $newcfg{'vlx2mqtt.external_recovery_topic'} =
        vlx_trim($cgi->param('external_recovery_topic'))
        || vlx_trim($cfg->{'vlx2mqtt.external_recovery_topic'})
        || 'vlx2mqtt/recovery/powercycle_required';
    $newcfg{'vlx2mqtt.preventive_recovery_hours'} = vlx_trim($cgi->param('preventive_recovery_hours'));

    my $validation_error = validate_config(\%newcfg);
    if ($validation_error) {
        my %validation_fallback = (
            'CFG.INVALID_RAIN_READ_TIMEOUT' => 'Rain read timeout must be a number >= 1 second',
            'CFG.INVALID_EVENT_MONITOR_INTERVAL' => 'Event monitor interval must be an integer >= 30 seconds',
            'CFG.INVALID_EVENT_STALE_WARN_SECONDS' => 'Event stale warning threshold must be an integer >= 60 seconds',
            'CFG.INVALID_RUNTIME_RECOVERY_COMMAND_WEIGHT' => 'Command runtime recovery weight must be an integer >= 1',
            'CFG.INVALID_RUNTIME_RECOVERY_RAIN_WEIGHT' => 'Rain runtime recovery weight must be an integer >= 1',
        );
        $notice = lang($validation_error, $validation_fallback{$validation_error} // $validation_error);
        $notice_class = 'notice-error';
        $notice_visible = 1;
        $cfg = \%newcfg;
    } else {
        eval { save_cfg_hash($config_file, \%newcfg); };
        if ($@) {
            $notice = lang('CFG.SAVE_FAILED', 'Saving configuration failed') . ': ' . maybe_unmangle($@);
            $notice_class = 'notice-error';
            $notice_visible = 1;
            $cfg = \%newcfg;
        } else {
            # The daemon reads its config only at startup, so restart it right
            # away to make the saved values effective (same gated POST/CSRF
            # context as the save itself; run_service_action logs the action).
            my $restart = run_service_action('restart');
            if ($restart->{error}) {
                $notice = lang('CFG.SAVE_OK_RESTART_FAILED', 'Configuration saved, but restarting the service failed. Please restart it manually.');
                $notice_class = 'notice-error';
            } else {
                $notice = lang('CFG.SAVE_OK_RESTARTED', 'Configuration saved and service restarted. The KLF connection is re-established automatically - this can take a few seconds.');
                $notice_class = 'notice-success';
            }
            $notice_visible = 1;
            $cfg = \%newcfg;
        }
    }
} elsif ($cgi->param('save')) {
    $notice = $cfg_load_failed
        ? lang('CFG.CONFIG_UNREADABLE', 'Existing configuration could not be read - saving refused to avoid overwriting it. Please check vlx2mqtt.cfg.')
        : lang('CFG.CSRF_FAILED', 'Save rejected: invalid or missing security check (CSRF/PIN). Please submit the form again from this page.');
    $notice_class = 'notice-error';
    $notice_visible = 1;
}

my ($active, $pid) = service_status();
my $service_state = ($active eq 'active') ? 'OK' : 'STOPPED';
my $service_color = ($active eq 'active') ? 'green' : 'gray';

my $i18n_json = JSON->new->canonical(1)->encode({
    serviceError   => lang('UI.SERVICE_ERROR', 'Service status unavailable'),
    restarting     => lang('UI.RESTARTING', 'Restarting...'),
    restartFailed  => lang('UI.RESTART_FAILED', 'Restart failed'),
    stopping       => lang('UI.STOPPING', 'Stopping...'),
    stopFailed     => lang('UI.STOP_FAILED', 'Stop failed'),
    unknown        => lang('UI.UNKNOWN', 'unknown'),
    confirmRestart => lang('UI.CONFIRM_RESTART', 'Restart the VLX2MQTT service?'),
    confirmStop    => lang('UI.CONFIRM_STOP', 'Stop the VLX2MQTT service?'),
    showPassword   => lang('UI.SHOW_PASSWORD', 'Show password'),
    hidePassword   => lang('UI.HIDE_PASSWORD', 'Hide password'),
});

$template->param(
    I18N_JSON                           => $i18n_json,
    NOTICE                              => xml_escape(maybe_unmangle($notice)),
    NOTICE_CLASS                        => xml_escape($notice_class),
    NOTICE_VISIBLE                      => $notice_visible,
    DOC_LINK                            => xml_escape($doc_link),
    LBOX_EXPORT_HOST                    => xml_escape(export_host($cfg)),
    LBOX_VIU_PORT                       => '11883',
    LBOX_VO_PORT                        => '11884',
    LBOX_ROOT_TOPIC                     => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.root_topic'} || 'vlx2mqtt')),
    LBOX_TOPIC_IDENTIFIER               => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.topic_identifier'} || 'name')),
    klf_host                            => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.klf_host'})),
    klf_pw                              => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.klf_pw'})),
    mqtt_host                           => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.mqtt_host'})),
    mqtt_port                           => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.mqtt_port'})),
    mqtt_user                           => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.mqtt_user'})),
    mqtt_pw                             => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.mqtt_pw'})),
    root_topic                          => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.root_topic'})),
    initial_delay                       => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.initial_delay'})),
    connect_timeout                     => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.connect_timeout'})),
    moving_timeout                      => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.moving_timeout'})),
    backoff_max                         => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.backoff_max'})),
    logfile                             => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.logfile'})),
    debug_verbose_checked               => (cfg_bool($cfg->{'vlx2mqtt.verbose'}) ? 'checked' : ''),
    api_powercycle_enabled_checked => (cfg_bool($cfg->{'vlx2mqtt.api_powercycle_enabled'}) ? 'checked' : ''),
    recovery_notifications_enabled_checked => (cfg_bool($cfg->{'vlx2mqtt.recovery_notifications_enabled'}) ? 'checked' : ''),
    external_recovery_enabled_checked   => (cfg_bool($cfg->{'vlx2mqtt.external_recovery_enabled'}) ? 'checked' : ''),
    external_recovery_threshold         => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.external_recovery_threshold'})),
    runtime_recovery_command_weight     => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.runtime_recovery_command_weight'} || '2')),
    runtime_recovery_rain_weight        => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.runtime_recovery_rain_weight'} || '1')),
    external_recovery_cooldown          => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.external_recovery_cooldown'})),
    external_recovery_grace             => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.external_recovery_grace'})),
    external_recovery_topic             => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.external_recovery_topic'})),
    preventive_recovery_hours           => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.preventive_recovery_hours'})),
    topic_identifier_name_selected      => (($cfg->{'vlx2mqtt.topic_identifier'} || 'name') eq 'name' ? 'selected' : ''),
    topic_identifier_node_id_selected   => (($cfg->{'vlx2mqtt.topic_identifier'} || 'name') eq 'node_id' ? 'selected' : ''),
    rain_poll_interval                  => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.rain_poll_interval'} || '300')),
    rain_read_timeout                   => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.rain_read_timeout'} || '15.0')),
    rain_skip_during_recovery_checked   => (cfg_bool($cfg->{'vlx2mqtt.rain_skip_during_recovery'}) ? 'checked' : ''),
    publish_rain_raw_limit_checked      => (cfg_bool($cfg->{'vlx2mqtt.publish_rain_raw_limit'}) ? 'checked' : ''),
    event_monitor_interval             => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.event_monitor_interval'} || '60')),
    event_stale_warn_seconds            => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.event_stale_warn_seconds'} || '900')),
    status_refresh_interval             => xml_escape(maybe_unmangle($cfg->{'vlx2mqtt.status_refresh_interval'} || '300')),
    ICON_SRC                            => xml_escape(get_plugin_icon(128) || '/system/images/icons/vlx2mqtt/icon.svg'),
);

my $plugintitle  = 'VLX2MQTT KLF200 Bridge';
my $helplink     = $doc_link;
my $helptemplate = 'help.html';
our $htmlhead = qq{<link rel="stylesheet" href="/plugins/vlx2mqtt/css/vlx2mqtt.css?v=$css_version">
};
LoxBerry::Web::lbheader($plugintitle, $helplink, $helptemplate);
print $template->output();
LoxBerry::Web::lbfooter();

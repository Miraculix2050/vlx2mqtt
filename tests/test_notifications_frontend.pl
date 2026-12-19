use strict;
use warnings;
use utf8;
use Test::More;
use File::Temp qw(tempdir);
use File::Path qw(make_path);
use FindBin qw($Bin);
use CGI;
use Config::Simple;
use HTML::Template;

my $root = "$Bin/..";
open my $fh, '<:encoding(UTF-8)', "$root/webfrontend/htmlauth/index.cgi" or die $!;
my $source = do { local $/; <$fh> };
my $extracted = 'my $cgi = CGI->new; my $default_logfile = "unused-test.log"; my $cfg_load_failed=0;';
for my $variable ('%DEFAULTS', '@CFG_ORDER', '%CFG_BOOL_KEYS') {
    $source =~ /(my \Q$variable\E\s*=.*?^\);)/ms or die "Missing $variable";
    $extracted .= "\n$1\n";
}
for my $name (qw(cfg_bool bool_param load_cfg_hash save_cfg_hash)) {
    $source =~ /sub \Q$name\E\s*(\{.*?^\})/ms or die "Missing $name";
    my $block = $1;
    $extracted .= "\nsub $name $block\n";
}
$extracted .= <<'TEST';
my $directory = tempdir(CLEANUP => 1);
my $file = "$directory/config.cfg";
my $cfg = load_cfg_hash($file);
is($cfg->{'vlx2mqtt.recovery_notifications_enabled'}, '0', 'notifications default to disabled');
ok($CFG_BOOL_KEYS{'vlx2mqtt.recovery_notifications_enabled'}, 'notifications serialized as boolean');
for my $value (0, 1) {
    $cfg->{'vlx2mqtt.recovery_notifications_enabled'} = $value;
    save_cfg_hash($file, $cfg);
    is(cfg_bool(load_cfg_hash($file)->{'vlx2mqtt.recovery_notifications_enabled'}), $value, 'notification setting survives save/load');
}
is($cfg->{'vlx2mqtt.api_powercycle_enabled'}, '0', 'existing configuration defaults to disabled');
ok($CFG_BOOL_KEYS{'vlx2mqtt.api_powercycle_enabled'}, 'new option is serialized as boolean');
$cgi->param('api_powercycle_enabled', '1');
is(bool_param('api_powercycle_enabled'), '1', 'checked checkbox saves enabled');
$cgi->delete('api_powercycle_enabled');
is(bool_param('api_powercycle_enabled'), '0', 'unchecked checkbox saves disabled');
for my $value (0, 1) {
    $cfg->{'vlx2mqtt.api_powercycle_enabled'} = $value;
    save_cfg_hash($file, $cfg);
    my $loaded = load_cfg_hash($file);
    is(cfg_bool($loaded->{'vlx2mqtt.api_powercycle_enabled'}), $value, "save/load preserves checkbox $value");
    open my $saved, '<', $file or die $!;
    my $text = do {local $/; <$saved>};
    my $expected = $value ? 'true' : 'false';
    like($text, qr/^api_powercycle_enabled = $expected$/m, "INI stores $expected");
}
TEST
eval $extracted;
die $@ if $@;

for my $language (qw(de en)) {
    my $lang = Config::Simple->new("$root/templates/lang/language_$language.ini");
    ok($lang->param('UI.API_POWERCYCLE'), "$language checkbox label exists");
    ok($lang->param('HELP.API_POWERCYCLE'), "$language checkbox explanation exists");
    for my $checked ('', 'checked') {
        my $template = HTML::Template->new(filename => "$root/templates/index.html", die_on_bad_params => 0);
        $template->param(api_powercycle_enabled_checked => $checked);
        my $label = $lang->param('UI.API_POWERCYCLE');
        my $help = $lang->param('HELP.API_POWERCYCLE');
        $help = join(', ', @$help) if ref($help) eq 'ARRAY';
        $template->param('UI.API_POWERCYCLE' => $label);
        $template->param('HELP.API_POWERCYCLE' => $help);
        $template->param(recovery_notifications_enabled_checked => $checked);
        $template->param('UI.RECOVERY_NOTIFICATIONS' => $lang->param('UI.RECOVERY_NOTIFICATIONS'));
        ok($lang->param('HELP.RECOVERY_NOTIFICATIONS'), 'notification help available');
        my $html = $template->output;
        like($html, qr/id="recovery_notifications_enabled"[^>]*value="1" $checked>/, 'notification checkbox renders');
        like($html, qr/id="api_powercycle_enabled"[^>]*value="1" $checked>/, "$language renders checkbox '$checked'");
    }
}
like($source, qr/title=>'API_PowerCycle_Active'/, 'API active state remains in Loxone export');
like($source, qr/title=>'API_PowerCycle_Count'/, 'API count remains in Loxone export');
open my $template_file, '<:encoding(UTF-8)', "$root/templates/index.html" or die $!;
my $template_source = do { local $/; <$template_file> };
like($template_source, qr/id="api_powercycle_enabled".*id="external_recovery_enabled".*id="recovery_notifications_enabled"/s, 'recovery checkbox order is API, external, notification');
done_testing();

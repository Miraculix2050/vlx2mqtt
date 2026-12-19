#!/usr/bin/perl
use strict;
use warnings;
use utf8;
use JSON;
use HTML::Entities qw(encode_entities);
use LoxBerry::Log;

binmode STDIN, ':raw';
my $payload = JSON->new->utf8->decode(do { local $/; <STDIN> });
my %paths = (
    reconnect => 'Wiederverbindung ohne Gateway-Neustart',
    api => 'bestätigter API-Neustart mit erfolgreicher Wiederanmeldung',
    api_attempt => 'API-Neustartversuch',
    api_unconfirmed => 'Wiederverbindung nach unbestätigtem API-Neustartversuch',
    external => 'Wiederverbindung nach externer Power-Cycle-Anforderung (Ausführung des Strom-Neustarts nicht bestätigt)',
);
die "Invalid recovery result\n" unless $payload->{result} =~ /^(success|failed)$/;
die "Invalid recovery path\n" unless exists $paths{$payload->{path}};
die "Invalid recovery episode\n" unless defined $payload->{episode} && $payload->{episode} =~ /^[A-Za-z0-9-]{1,128}$/;

sub already_delivered {
    my @notifications = LoxBerry::Log::get_notifications("vlx2mqtt", "Recovery");
    die "Could not read LoxBerry notifications\n" if grep { !defined $_ } @notifications;
    for my $notification (@notifications) {
        next unless ref($notification) eq "HASH";
        return 1 if ($notification->{recovery_episode} // "") eq $payload->{episode}
                 && ($notification->{recovery_result} // "") eq $payload->{result};
    }
    return 0;
}

# Retry after an uncertain subprocess outcome must not insert the same result again.
exit 0 if already_delivered();
my $success = $payload->{result} eq 'success';
my %failed_paths = (
    reconnect => 'Wiederverbindungsversuch',
    api => 'bestätigter API-Neustart',
    api_attempt => 'API-Neustartversuch',
    api_unconfirmed => 'unbestätigter API-Neustartversuch',
    external => 'externe Power-Cycle-Anforderung (Ausführung des Strom-Neustarts nicht bestätigt)',
);
my $message = $success
    ? 'Recovery erfolgreich: KLF200 wieder erreichbar. Weg: ' . $paths{$payload->{path}} . '.'
    : 'Recovery fehlgeschlagen: KLF200 weiterhin nicht erreichbar. Letzter Recovery-Weg: ' . $failed_paths{$payload->{path}} . '. Details im VLX2MQTT-Log.';
# LoxBerry's notification CGI prints Unicode strings without a UTF-8 layer.
# Keep raw text Unicode and provide ASCII HTML through its notification attributes.
my $message_html = encode_entities($message, '<>&"');
$message_html =~ s/([^\x00-\x7f])/sprintf('&#x%X;', ord($1))/ge;
LoxBerry::Log::notify_ext({
    PACKAGE => 'vlx2mqtt', NAME => 'Recovery', MESSAGE => $message,
    CONTENTHTML => $message_html,
    SEVERITY => ($success ? 6 : 3), _ISPLUGIN => 1,
    recovery_episode => $payload->{episode}, recovery_result => $payload->{result},
});

# notify_ext has no reliable success return; confirm the persisted result via the public reader.
die "LoxBerry recovery notification was not persisted\n" unless already_delivered();

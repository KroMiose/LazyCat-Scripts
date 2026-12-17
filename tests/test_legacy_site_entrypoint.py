"""Site-aware main aliases in the Shell client: inventory -> Match blocks -> native OpenSSH.

Uses the real mikefarah yq (the parser the client requires) and asks the
system ssh for effective destinations, so the test covers the generated text
and how OpenSSH evaluates it. The generated site probe is exercised with
stubbed routing/neighbor commands; only its fixed PATH line is redirected.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from lib.support import ROOT, environment, snapshot

HOME_MAC = '02:00:5e:00:00:01'
OFFICE_MAC = '02:00:5e:00:00:02'
INVENTORY = f'''version: 1
sites:
  home:
    gateways: ["{HOME_MAC}", "02:00:00:00:00:0A"]
  office:
    gateways: ["{OFFICE_MAC}"]
hosts:
  star:
    site: home
    lan_host: 192.0.2.16
    wan_host: star.example.test
    wan_port: 2222
    user: miose
  mini:
    site: home
    lan_host: 192.0.2.20
    via: star
    user: miose
  corp:
    site: office
    lan_host: 198.51.100.88
    tun_host: 192.0.2.16
    tun_port: 6022
    wan_host: 192.0.2.16
    wan_port: 6022
    wan_via: star
    from: {{home: tun}}
    user: miose
  desk:
    site: office
    lan_host: 198.51.100.106
    via: corp
    user: spider
  cloud:
    wan_host: 203.0.113.7
    user: root
'''


def require_yq():
    path = shutil.which('yq')
    if not path:
        raise AssertionError('mikefarah yq is required for site inventory tests')
    return path


class SiteFixture:
    def prepare(self, home, inventory):
        binary = home / 'bin'; binary.mkdir()
        (home / 'inventory.yaml').write_text(inventory)
        (binary / 'curl').write_text(
            '#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && { cp "$HOME/inventory.yaml" "$2"; exit 0; }; shift; done; exit 22\n')
        (binary / 'yq').symlink_to(require_yq())
        (binary / 'curl').chmod(0o755)
        meta = home / '.lazycat/ssh/meta.env'; meta.parent.mkdir(parents=True)
        meta.write_text('RAW_URL=https://example.invalid/inventory.yaml\n')
        (home / '.ssh').mkdir()
        (home / '.ssh/config').write_text('Host user-entry\n HostName original.invalid\n')
        return binary

    def sync(self, home, binary):
        return subprocess.run(['/bin/bash', str(ROOT / 'ssh/client/lazycat-ssh.sh'), 'sync'],
                              env=environment(home, {'PATH': str(binary) + ':/usr/bin:/bin'}),
                              capture_output=True, text=True, timeout=30)

    def effective(self, home, alias):
        result = subprocess.run(['/usr/bin/ssh', '-G', '-F', str(home / '.ssh/config'), alias],
                                env=environment(home), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        values = dict(line.split(' ', 1) for line in result.stdout.splitlines() if ' ' in line)
        return values['hostname'], values['port'], values.get('proxyjump', 'none')


class LegacySite(SiteFixture, unittest.TestCase):
    def test_main_alias_follows_gateway_mac(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); binary = self.prepare(home, INVENTORY)
            result = self.sync(home, binary)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            probe = home / '.ssh/config.d/lazycat-site.sh'
            self.assertEqual(probe.stat().st_mode & 0o777, 0o700)
            generated = (home / '.ssh/config.d/lazycat.conf').read_text()
            self.assertIn(f'Match originalhost star exec "{probe} {HOME_MAC} 02:00:00:00:00:0a"', generated)

            # Redirect only the probe's fixed PATH to stubbed system commands.
            stubs = home / 'stubs'; stubs.mkdir()
            (stubs / 'uname').write_text('#!/bin/sh\necho Darwin\n')
            (stubs / 'netstat').write_text(
                '#!/bin/sh\nprintf "default 10.9.0.1 UGScg en0\\ndefault link#26 UCSIg bridge100\\n"\n')
            (stubs / 'arp').write_text('#!/bin/sh\necho "? ($2) at $(cat "$HOME/gateway-mac") on en0 ifscope [ethernet]"\n')
            (stubs / 'ping').write_text('#!/bin/sh\nexit 1\n')
            for path in stubs.iterdir(): path.chmod(0o755)
            text = probe.read_text()
            self.assertIn('\nPATH=/usr/sbin:/sbin:/usr/bin:/bin\n', text)
            probe.write_text(text.replace('\nPATH=/usr/sbin:/sbin:/usr/bin:/bin\n', f'\nPATH={stubs}:/usr/bin:/bin\n'))

            expected = {
                # macOS prints unpadded octets; the probe must normalize them.
                '2:0:0:0:0:A': {'star': ('192.0.2.16', '22', 'none'), 'mini': ('192.0.2.20', '22', 'none'),
                                      'corp': ('192.0.2.16', '6022', 'none'), 'desk': ('198.51.100.106', '22', 'corp')},
                '02:00:5e:00:00:02': {'star': ('star.example.test', '2222', 'none'), 'mini': ('192.0.2.20', '22', 'star'),
                                      'corp': ('198.51.100.88', '22', 'none'), 'desk': ('198.51.100.106', '22', 'none')},
                '2:0:0:0:0:1': {'star': ('star.example.test', '2222', 'none'), 'mini': ('192.0.2.20', '22', 'star'),
                                'corp': ('192.0.2.16', '6022', 'star'), 'desk': ('198.51.100.106', '22', 'corp')},
            }
            for mac, aliases in expected.items():
                (home / 'gateway-mac').write_text(mac + '\n')
                for alias, destination in aliases.items():
                    with self.subTest(gateway=mac, alias=alias):
                        self.assertEqual(self.effective(home, alias), destination)
            # Suffix aliases keep their fixed routes and unknown-site hosts are untouched.
            self.assertEqual(self.effective(home, 'mini-wan'), ('192.0.2.20', '22', 'star-wan'))
            self.assertEqual(self.effective(home, 'corp-tun'), ('192.0.2.16', '6022', 'none'))
            self.assertEqual(self.effective(home, 'cloud'), ('203.0.113.7', '22', 'none'))
            self.assertNotIn('Match originalhost cloud', generated)

    def test_invalid_site_inventory_does_not_publish_configuration(self):
        cases = {
            'invalid MAC': (INVENTORY.replace(OFFICE_MAC, '02:00:5e:00:00'), '无效 MAC'),
            'undefined site': (INVENTORY.replace('site: office\n    lan_host: 198.51.100.106', 'site: lab\n    lan_host: 198.51.100.106'), '未定义的站点'),
            'own site in from': (INVENTORY.replace('from: {home: tun}', 'from: {office: tun}'), '不能包含主机自身站点'),
            'unconfigured from route': (INVENTORY.replace('from: {home: tun}', 'from: {home: bogus}'), '不可用'),
            'site without lan': (INVENTORY.replace('    lan_host: 192.0.2.16\n', ''), '必须提供 lan_host'),
            'away without site': (INVENTORY.replace('  cloud:\n', '  cloud:\n    away: wan\n'), '必须同时配置 site'),
            'jump with whitespace': (INVENTORY.replace('via: corp', 'via: "corp ProxyCommand=x"'), 'ProxyJump 无效'),
            'gateways not a list': (INVENTORY.replace(f'gateways: ["{OFFICE_MAC}"]', f'gateways: "{OFFICE_MAC}"'), '非空列表'),
        }
        for name, (inventory, message) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                home = Path(directory); binary = self.prepare(home, inventory)
                self.assertNotEqual(inventory, INVENTORY)
                before = snapshot(home / '.ssh')
                result = self.sync(home, binary)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(message, result.stdout + result.stderr)
                self.assertEqual(snapshot(home / '.ssh'), before)


class LegacySiteProbe(SiteFixture, unittest.TestCase):
    """The generated probe retries transient gaps and records why it decided "not here"."""

    NETSTAT = '#!/bin/sh\nn=$(cat "$HOME/netstat-calls" 2>/dev/null || echo 0); echo $((n+1)) > "$HOME/netstat-calls"\n' \
              '[ "$n" -lt "$(cat "$HOME/netstat-empty")" ] && exit 0\nprintf "default 10.9.0.1 UGScg en0\\n"\n'
    ARP = '#!/bin/sh\nn=$(cat "$HOME/arp-calls" 2>/dev/null || echo 0); echo $((n+1)) > "$HOME/arp-calls"\n' \
          '[ "$n" -lt "$(cat "$HOME/arp-empty")" ] && { echo "? ($2) at (incomplete) on en0 ifscope [ethernet]"; exit 0; }\n' \
          'echo "? ($2) at $(cat "$HOME/gateway-mac") on en0 ifscope [ethernet]"\n'

    def probe(self, home, mac, netstat_empty=0, arp_empty=0):
        for name, value in (('gateway-mac', mac), ('netstat-empty', netstat_empty), ('arp-empty', arp_empty)):
            (home / name).write_text(f'{value}\n')
        for name in ('netstat-calls', 'arp-calls'):
            (home / name).unlink(missing_ok=True)
        return subprocess.run([str(home / '.ssh/config.d/lazycat-site.sh'), HOME_MAC],
                              env=environment(home), capture_output=True, text=True, timeout=10).returncode

    def test_probe_retries_transient_gaps_and_logs_misses(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); binary = self.prepare(home, INVENTORY)
            self.assertEqual(self.sync(home, binary).returncode, 0)
            stubs = home / 'stubs'; stubs.mkdir()
            (stubs / 'uname').write_text('#!/bin/sh\necho Darwin\n')
            (stubs / 'netstat').write_text(self.NETSTAT)
            (stubs / 'arp').write_text(self.ARP)
            (stubs / 'ping').write_text('#!/bin/sh\nexit 1\n')
            for path in stubs.iterdir(): path.chmod(0o755)
            probe = home / '.ssh/config.d/lazycat-site.sh'
            probe.write_text(probe.read_text().replace('\nPATH=/usr/sbin:/sbin:/usr/bin:/bin\n', f'\nPATH={stubs}:/usr/bin:/bin\n'))
            log = home / '.lazycat/ssh/site.log'

            # Route table or neighbor entry briefly missing: a later round still finds home.
            self.assertEqual(self.probe(home, HOME_MAC, netstat_empty=1), 0)
            self.assertEqual(self.probe(home, HOME_MAC, arp_empty=2), 0)
            self.assertFalse(log.exists())

            # Another site's gateway is conclusive: no retries, one log line naming what was seen.
            self.assertEqual(self.probe(home, OFFICE_MAC), 1)
            self.assertEqual((home / 'netstat-calls').read_text().strip(), '1')
            line = log.read_text().splitlines()[-1]
            self.assertIn('other-site rounds=1', line)
            self.assertIn(f'10.9.0.1={OFFICE_MAC}', line)

            # Gaps that persist end after three rounds and say so.
            self.assertEqual(self.probe(home, HOME_MAC, netstat_empty=9), 1)
            self.assertIn('no-gateway rounds=3', log.read_text().splitlines()[-1])
            self.assertEqual(self.probe(home, HOME_MAC, arp_empty=9), 1)
            self.assertIn('no-gateway-mac rounds=3', log.read_text().splitlines()[-1])

            # The log stays bounded.
            log.write_text('old\n' * 400)
            self.assertEqual(self.probe(home, OFFICE_MAC), 1)
            lines = log.read_text().splitlines()
            self.assertEqual(len(lines), 200)
            self.assertIn('other-site', lines[-1])


class LegacyAutoSync(SiteFixture, unittest.TestCase):
    """Scheduled entrypoint: sync the inventory, or keep the published files and still renew."""

    def run_command(self, home, binary, command):
        return subprocess.run(['/bin/bash', str(ROOT / 'ssh/client/lazycat-ssh.sh'), command],
                              env=environment(home, {'PATH': str(binary) + ':/usr/bin:/bin'}),
                              capture_output=True, text=True, timeout=30)

    def test_repeated_auto_sync_does_not_rewrite_or_back_up_ssh_config(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); binary = self.prepare(home, INVENTORY)
            first = self.run_command(home, binary, 'auto-sync')
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertTrue((home / '.ssh/config').read_text().startswith('# >>> LazyCat SSH BEGIN >>>\nInclude '))
            before = snapshot(home / '.ssh')
            second = self.run_command(home, binary, 'auto-sync')
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertIn('未改动', second.stdout + second.stderr)
            self.assertEqual(snapshot(home / '.ssh'), before)

    def test_invalid_inventory_keeps_configuration_and_still_renews(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); binary = self.prepare(home, INVENTORY)
            self.assertEqual(self.run_command(home, binary, 'sync').returncode, 0)
            published = {p: (home / '.ssh' / p).read_bytes() for p in ('config', 'config.d/lazycat.conf', 'config.d/lazycat-site.sh')}
            # The inventory now enables CA renewal but contains an invalid jump.
            (home / 'inventory.yaml').write_text(
                INVENTORY.replace('version: 1\n', 'version: 1\nca:\n  ssh_host: fixture-ca\n').replace('via: corp', 'via: "corp x"'))
            (binary / 'ssh').write_text('#!/bin/sh\necho "$@" >> "$HOME/ssh-calls.log"\nexit 255\n')
            (binary / 'ssh').chmod(0o755)
            result = self.run_command(home, binary, 'auto-sync')
            output = result.stdout + result.stderr
            self.assertIn('ProxyJump 无效', output)
            self.assertIn('改为仅续签证书', output)
            # Renewal was attempted against the CA host even though the sync failed;
            # the fixture CA refuses, so the scheduled run reports failure.
            self.assertIn('fixture-ca', (home / 'ssh-calls.log').read_text())
            self.assertNotEqual(result.returncode, 0, output)
            for path, content in published.items():
                self.assertEqual((home / '.ssh' / path).read_bytes(), content, path)


if __name__ == '__main__':
    unittest.main()

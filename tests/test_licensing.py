# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Licence housekeeping: the release's third-party source bundle must track
the Dockerfile's pinned upstream versions, and vendored code must carry its
licence text."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text()
COLLECTOR = (ROOT / "scripts" / "collect_third_party_sources.sh").read_text()
RELEASE = (ROOT / ".github" / "workflows" / "release.yml").read_text()


def _docker_args():
    return dict(re.findall(r"^ARG (\w+)=(\S+)", DOCKERFILE, re.M))


def test_collector_reads_every_pin_from_the_dockerfile():
    used = set(re.findall(r"\$\(arg (\w+)\)", COLLECTOR))
    assert used == {"PSGPLAY_COMMIT", "ZXTUNE_REV", "SC68_URL", "SC68_SHA256",
                    "UADE_URL", "UADE_SHA256", "BENCODETOOLS_REF", "LIBZAKALWE_REF",
                    "BENCODETOOLS_COMMIT", "LIBZAKALWE_COMMIT",
                    "LIBGME_URL", "LIBGME_SHA256", "LIBOPENMPT_VERSION", "LIBOPENMPT_SHA256",
                    "LIBKSS_COMMIT", "HT_COMMIT", "PSFLIB_COMMIT", "MILKYTRACKER_COMMIT",
                    "DEVILBOX_COMMIT", "PORTABLE_MDX_COMMIT", "KSS_DRIVERS_COMMIT",
                    "MGSDRV_H_SHA256", "GOATTRACKER_VERSION", "GOATTRACKER_SHA256",
                    "SUNVOX_LIB_VERSION", "SUNVOX_LIB_SHA256", "FURNACE_COMMIT",
                    "LIBXMP_VERSION", "LIBXMP_SHA256", "ADLMIDI_VERSION", "ADLMIDI_SHA256",
                    "OPNMIDI_VERSION", "OPNMIDI_SHA256", "MUNT_VERSION", "MUNT_SHA256",
                    "ZEROCONF_VERSION", "ZEROCONF_SHA256", "ADPLUG_VERSION", "ADPLUG_SHA256",
                    "ADPLAY_VERSION", "ADPLAY_SHA256", "LHASA_VERSION", "LHASA_SHA256",
                    "FLUIDSYNTH_VERSION", "FLUIDSYNTH_SHA256", "GCEM_COMMIT", "GCEM_SHA256"}
    # (the SID chain's pins are read in a loop: ``arg "${key}_VERSION"``)
    assert 'for c in libresidfp:RESIDFP libsidplayfp:LIBSIDPLAYFP sidplayfp:SIDPLAYFP' in COLLECTOR
    used |= {f"{k}_{f}" for k in ("RESIDFP", "LIBSIDPLAYFP", "SIDPLAYFP") for f in ("VERSION", "SHA256")}
    args = _docker_args()
    for name in used:
        assert name in args, f"Dockerfile lost ARG {name}"


def test_dockerfile_uses_the_pins_it_declares():
    # Each pinned version must actually drive the build, so the source bundle
    # corresponds to the binaries in the image.
    assert '"zeroconf==${ZEROCONF_VERSION}"' in DOCKERFILE      # (the LGPL one: installed at the pin)
    assert 'checkout "$PSGPLAY_COMMIT"' in DOCKERFILE
    assert "${ZXTUNE_REV}/linux/${ZXARCH}/zxtune_${ZXTUNE_REV}_linux_" in DOCKERFILE
    assert '"$SC68_URL"' in DOCKERFILE
    assert '"$UADE_URL"' in DOCKERFILE
    # kssrender builds the libkss commit the collector bundles (build.sh's own
    # default — for a build without the Dockerfile — is the same commit).
    assert 'LIBKSS_COMMIT="$LIBKSS_COMMIT"' in DOCKERFILE
    kss_default = re.search(r'LIBKSS_COMMIT="\$\{LIBKSS_COMMIT:-(\w+)\}"',
                            (ROOT / "soniqboom/native/kssrender/build.sh").read_text())
    assert kss_default and kss_default.group(1) == _docker_args()["LIBKSS_COMMIT"]
    # dsfrender likewise builds the Highly Theoretical and psflib commits the
    # collector bundles.
    assert 'HT_COMMIT="$HT_COMMIT" PSFLIB_COMMIT="$PSFLIB_COMMIT"' in DOCKERFILE
    dsf_build = (ROOT / "soniqboom/native/dsfrender/build.sh").read_text()
    for name in ("HT_COMMIT", "PSFLIB_COMMIT"):
        default = re.search(r'%s="\$\{%s:-(\w+)\}"' % (name, name), dsf_build)
        assert default and default.group(1) == _docker_args()[name], name
    # milkyrender likewise builds the MilkyTracker commit the collector bundles.
    assert 'MILKYTRACKER_COMMIT="$MILKYTRACKER_COMMIT"' in DOCKERFILE
    milky_default = re.search(r'MILKYTRACKER_COMMIT="\$\{MILKYTRACKER_COMMIT:-(\w+)\}"',
                              (ROOT / "soniqboom/native/milkyrender/build.sh").read_text())
    assert milky_default and milky_default.group(1) == _docker_args()["MILKYTRACKER_COMMIT"]
    # mlrender likewise builds the DEViLBOX commit the collector bundles.
    assert 'DEVILBOX_COMMIT="$DEVILBOX_COMMIT"' in DOCKERFILE
    ml_default = re.search(r'DEVILBOX_COMMIT="\$\{DEVILBOX_COMMIT:-(\w+)\}"',
                           (ROOT / "soniqboom/native/mlrender/build.sh").read_text())
    assert ml_default and ml_default.group(1) == _docker_args()["DEVILBOX_COMMIT"]
    # mdxrender likewise builds the portable_mdx commit the collector bundles.
    assert 'PORTABLE_MDX_COMMIT="$PORTABLE_MDX_COMMIT"' in DOCKERFILE
    mdx_default = re.search(r'PORTABLE_MDX_COMMIT="\$\{PORTABLE_MDX_COMMIT:-(\w+)\}"',
                            (ROOT / "soniqboom/native/mdxrender/build.sh").read_text())
    assert mdx_default and mdx_default.group(1) == _docker_args()["PORTABLE_MDX_COMMIT"]
    assert '"https://github.com/yosshin4004/portable_mdx/archive/${PORTABLE_MDX_COMMIT}.tar.gz"' in COLLECTOR
    # kssrender's MGSDRV header, gt2reloc, sunvoxrender and furnace build what
    # the collector bundles (each build.sh's own default the same pin).
    native = ROOT / "soniqboom/native"
    for name, build in (("KSS_DRIVERS_COMMIT", "kssrender"), ("MGSDRV_H_SHA256", "kssrender"),
                        ("GOATTRACKER_VERSION", "goattracker"), ("GOATTRACKER_SHA256", "goattracker"),
                        ("SUNVOX_LIB_VERSION", "sunvoxrender"), ("SUNVOX_LIB_SHA256", "sunvoxrender"),
                        ("FURNACE_COMMIT", "furnace"),
                        ("LIBXMP_VERSION", "xmprender"), ("LIBXMP_SHA256", "xmprender"),
                        ("ADLMIDI_VERSION", "midirender"), ("ADLMIDI_SHA256", "midirender"),
                        ("OPNMIDI_VERSION", "midirender"), ("OPNMIDI_SHA256", "midirender"),
                        ("MUNT_VERSION", "midirender"), ("MUNT_SHA256", "midirender")):
        assert f'{name}="${name}"' in DOCKERFILE, name
        default = re.search(r'%s="\$\{%s:-([\w.]+)\}"' % (name, name),
                            (native / build / "build.sh").read_text())
        assert default and default.group(1) == _docker_args()[name], name
    # A missing tag must fail the step, not silently build the default branch.
    # … and the tag must still be the commit it was when pinned.
    for name in ("BENCODETOOLS", "LIBZAKALWE"):
        assert f'git checkout -q "${name}_REF" \\\n           && [ "$(git rev-parse HEAD)" = "${name}_COMMIT" ]' in DOCKERFILE, name
        assert re.fullmatch(r"[0-9a-f]{40}", _docker_args()[f"{name}_COMMIT"]), name
    # The SID chain builds what it pins, from the URL the source collector fetches.
    for key, name in (("RESIDFP", "libresidfp"), ("LIBSIDPLAYFP", "libsidplayfp"),
                      ("SIDPLAYFP", "sidplayfp")):
        assert f'sid_src {name} "${key}_VERSION" "${key}_SHA256"' in DOCKERFILE, name
    assert ('"https://github.com/libsidplayfp/$1/releases/download/v$2/$1-$2.tar.gz"'
            in DOCKERFILE)
    assert ('"https://github.com/libsidplayfp/${name}/releases/download/v${ver}/${name}-${ver}.tar.gz"'
            in COLLECTOR)
    # …and links the reSIDfp engine (without it every SID would fail to render).
    assert "readelf -d /out/lib/libsidplayfp.so" in DOCKERFILE
    # libopenmpt builds the release tarball the collector fetches.
    url = "https://lib.openmpt.org/files/libopenmpt/src/libopenmpt-${%s}+release.autotools.tar.gz"
    assert '"' + url % "LIBOPENMPT_VERSION" + '"' in DOCKERFILE
    assert '"' + url % "OMPTVER" + '"' in COLLECTOR
    assert "COPY --from=openmpt /out/ /out/" in DOCKERFILE
    # AdPlug and adplay build the release tarballs the collector fetches, and
    # adplay links that libadplug; oplvoices has a static copy of the release.
    for url in ("https://github.com/adplug/adplug/releases/download/adplug-${ADPLUG_VERSION}/adplug-${ADPLUG_VERSION}.tar.bz2",
                "https://github.com/adplug/adplay-unix/releases/download/v${ADPLAY_VERSION}/adplay-${ADPLAY_VERSION}.tar.bz2"):
        assert f'"{url}"' in DOCKERFILE and f'"{url}"' in COLLECTOR, url
    assert "COPY --from=adplug /out/ /out/" in DOCKERFILE
    assert "readelf -d /out/bin/adplay" in DOCKERFILE
    assert "readelf -d /out/bin/oplvoices 2>/dev/null | grep -q 'libadplug'" in DOCKERFILE
    assert "sh /src/native/oplvoices/build.sh /out/bin /tmp/adplug-src" in DOCKERFILE
    own = (ROOT / "soniqboom/native/oplvoices/build.sh").read_text()
    assert "https://github.com/adplug/adplug/releases/download/adplug-$ADPLUG_VER/adplug-$ADPLUG_VER.tar.bz2" in own
    patches = sorted((ROOT / "soniqboom/native/oplvoices/patches").glob("*.patch"))
    assert patches and all(re.search(r"^\+ \* Modified \d{4}-\d\d-\d\d for SoniqBoom", p.read_text(), re.M)
                           for p in patches)
    # lhasa and FluidSynth (with the gcem revision FluidSynth itself pins)
    # likewise build what the collector fetches.
    for url in ("https://github.com/fragglet/lhasa/releases/download/v${LHASA_VERSION}/lhasa-${LHASA_VERSION}.tar.gz",
                "https://github.com/FluidSynth/fluidsynth/archive/refs/tags/v${FLUIDSYNTH_VERSION}.tar.gz",
                "https://github.com/kthohr/gcem/archive/${GCEM_COMMIT}.zip"):
        assert f'"{url}"' in DOCKERFILE and f'"{url}"' in COLLECTOR, url
    assert 'grep -q "GCEM_REVISION \\"${GCEM_COMMIT}\\"" /tmp/fluidsynth/cmake_admin/FindGCEM.cmake' in DOCKERFILE
    for stage in ("lhasa", "fluidsynth"):
        assert f"COPY --from={stage} /out/ /out/" in DOCKERFILE, stage
    # FluidSynth writes WAV files (``-a file -T wav``) only through libsndfile.
    assert "-Denable-libsndfile=on -Denable-aufile=on" in DOCKERFILE
    assert "readelf -d /out/lib/libfluidsynth.so.3 2>/dev/null | grep -q 'libsndfile'" in DOCKERFILE
    # Each source build gets Debian's hardening flags (CMake doesn't read
    # CPPFLAGS, so they go into CFLAGS / CXXFLAGS for FluidSynth).
    for stage in ("adplug", "lhasa", "fluidsynth"):
        body = DOCKERFILE.split(f" AS {stage}\n")[1].split("\nFROM ")[0]
        assert 'dpkg-buildflags --export=sh)"' in body, stage
    assert 'export CFLAGS="$CFLAGS $CPPFLAGS" CXXFLAGS="$CXXFLAGS $CPPFLAGS"' in DOCKERFILE
    # Debian's adplay (AdPlug 2.3.3), FluidSynth (2.4.4) and lhasa (0.4.0)
    # must not come back beside the builds: the runtime's apt packages.
    runtime = DOCKERFILE.split("# ═══════════════════════════════ Stage 2: runtime")[1]
    apt = re.search(r"apt-get install -y --no-install-recommends \\\n(.*?)&& rm -rf", runtime, re.S)
    pkgs = set(apt.group(1).replace("\\", " ").split())
    assert not pkgs & {"adplay", "fluidsynth", "libfluidsynth3", "lhasa"}, pkgs
    assert not any(p.startswith("libadplug") for p in pkgs), pkgs
    assert {"libbinio1v5", "libgomp1", "libsndfile1", "fluid-soundfont-gm", "flac"} <= pkgs, pkgs
    assert "libadplug-dev" not in DOCKERFILE
    assert not re.search(r"git checkout[^\n]*\|\| true", DOCKERFILE)


def test_release_attaches_sources_and_debian_manifest():
    assert "scripts/collect_third_party_sources.sh" in RELEASE
    assert 'NAME="soniqboom-${VERSION}-third-party-sources"' in RELEASE
    assert 'gh release upload "${GITHUB_REF_NAME}" "${NAME}.tar"' in RELEASE
    assert "dpkg-query" in RELEASE and "debian-packages-" in RELEASE
    assert "needs: [release, docker-build]" in RELEASE
    # The image tags go out only after every source asset is attached.
    assert "needs: [docker-build, release-manifests]" in RELEASE
    assert "scripts/collect_debian_sources.sh" in RELEASE
    assert '"${NAME}.tar" "${NAME}.txt"' in RELEASE


def test_downloads_are_hash_checked():
    for name in ("ZXTUNE_SHA256_X86_64", "ZXTUNE_SHA256_ARM64", "SC68_SHA256", "UADE_SHA256",
                 "LIBGME_SHA256", "RESIDFP_SHA256", "LIBSIDPLAYFP_SHA256", "SIDPLAYFP_SHA256",
                 "LIBOPENMPT_SHA256", "MGSDRV_H_SHA256", "GOATTRACKER_SHA256", "SUNVOX_LIB_SHA256",
                 "LIBXMP_SHA256", "ADLMIDI_SHA256", "OPNMIDI_SHA256", "MUNT_SHA256",
                 "ADPLUG_SHA256", "ADPLAY_SHA256", "LHASA_SHA256", "FLUIDSYNTH_SHA256",
                 "GCEM_SHA256"):
        assert re.search(rf"^ARG {name}=[0-9a-f]{{64}}$", DOCKERFILE, re.M), name
    for f in ("/tmp/zx.tar.gz", "/tmp/sc68.tar.gz", "/tmp/uade.tar.bz2", "/tmp/libgme.tar.gz",
              "/tmp/libopenmpt.tar.gz", "/tmp/adplug.tar.bz2", "/tmp/adplay.tar.bz2",
              "/tmp/lhasa.tar.gz", "/tmp/fluidsynth.tar.gz", "/tmp/gcem.zip"):
        assert f'  {f}" | sha256sum -c -' in DOCKERFILE, f
    assert 'echo "$3  /tmp/$1.tar.gz" | sha256sum -c -' in DOCKERFILE      # the SID chain


def test_a_failed_renderer_step_fails_the_build_unless_allowed():
    """Every best-effort renderer step stops the build where it failed (so
    Docker never caches the failed step as done), unless
    ALLOW_MISSING_RENDERERS=1; every build stage declares that ARG."""
    import re
    assert "|| echo \"NOTE:" not in DOCKERFILE
    notes = re.findall(r'\{ echo "NOTE: [^"]*" >&2; '
                       r'\[ "\$ALLOW_MISSING_RENDERERS" = 1 \] \|\| exit 1; \}', DOCKERFILE)
    assert len(notes) >= 28
    # every NOTE is one of them (a plain ``echo "NOTE: …"`` would let the build go on)
    assert len(re.findall(r'echo "NOTE:', DOCKERFILE)) == len(notes)
    assert 'echo "NOTE: no zxtune123 prebuilt for $(uname -m)' in "".join(notes)
    for stage in re.findall(r"^FROM python:3\.12-slim-trixie AS (\w+)$", DOCKERFILE, re.M):
        body = DOCKERFILE.split(f"AS {stage}\n", 1)[1].split("\nFROM ", 1)[0]
        if "ALLOW_MISSING_RENDERERS" in body:
            assert body.lstrip().startswith("ARG ALLOW_MISSING_RENDERERS=0"), stage


def test_image_carries_third_party_licence_texts():
    doc = "/out/share/doc/third-party"
    gate = DOCKERFILE.split("# ── Gate: every renderer must be present")[1]
    for path in ("zxtune/LICENSE.md", "zxtune/3rdparty/unrar/license.txt",
                 "psgplay/licence/GPL-2.0", "psgplay/lib/toslibc/licence/GPL-2.0",
                 "sc68/COPYING", "uade/COPYING", "uade/COPYING.GPL",
                 "bencodetools/LICENSE", "libzakalwe/COPYING", "libgme/license.txt",
                 "libresidfp/COPYING", "libsidplayfp/COPYING", "sidplayfp/COPYING",
                 "libsidplayfp/hashlib-LICENSE", "sidplayfp/ghc-filesystem-LICENSE",
                 "libopenmpt/LICENSE", "libopenmpt/LICENSE.BSD-3-Clause.txt",
                 "libopenmpt/LICENSE.BSL-1.0.txt", "libopenmpt/TinyFFT-NOTICE",
                 "libkss/MGSDRV-NOTICE.txt", "goattracker/COPYING", "sunvox/sunvox.txt",
                 "sunvox/lib_sunvox-LICENSE", "furnace/LICENSE", "libxmp/libxmp-LICENSE",
                 "sawteethrender/NostalgicPlayer-LICENSE",
                 "soundmonrender/NostalgicPlayer-LICENSE", "libadlmidi/LICENSE",
                 "libadlmidi/NOTICE", "libopnmidi/LICENSE", "libopnmidi/NOTICE",
                 "munt/COPYING.LESSER.txt", "adplug/COPYING", "adplay/COPYING",
                 "lhasa/COPYING.md", "fluidsynth/LICENSE", "gcem/LICENSE", "gcem/NOTICE.txt"):
        assert f"{doc}/{path}" in gate, path
    assert "COPY --from=builder /out/share/                /usr/local/share/" in DOCKERFILE
    ignored = {l.strip() for l in (ROOT / ".dockerignore").read_text().splitlines()
               if l.strip() and not l.startswith("#")}
    for keep in ("LICENSE", "THIRD-PARTY-LICENSES.md", "soniqboom", "soniqboom/native"):
        assert keep not in ignored, keep


def test_vendored_code_ships_its_licence():
    hvl = (ROOT / "soniqboom" / "native" / "hvl" / "LICENSE").read_text()
    assert "BSD 3-Clause" in hvl and "Pete Gordon" in hvl
    assert (ROOT / "soniqboom" / "native" / "stsound" / "LICENSE").is_file()
    for port in ("sawteethrender", "soundmonrender"):
        np_lic = (ROOT / "soniqboom" / "native" / port / "NostalgicPlayer-LICENSE").read_text()
        assert "MIT" in np_lic and "Thomas Neumann" in np_lic, port
        assert "NostalgicPlayer-LICENSE" in (ROOT / "soniqboom" / "native" / port
                                             / f"{port}.c").read_text(), port
        assert "LICENSE_DIR" in (ROOT / "soniqboom" / "native" / port / "build.sh").read_text()
    # (the SoundMon port names NostalgicPlayer's MIT licence in the licence table)
    assert "NostalgicPlayer SoundMon player" in (ROOT / "THIRD-PARTY-LICENSES.md").read_text()


def test_sid_wasm_corresponds_to_its_committed_source():
    import hashlib
    src = ROOT / "soniqboom" / "native" / "sidwasm"
    build = (src / "build.sh").read_text()
    # libresidfp (reSIDfp, patched) and libsidplayfp: version, URL of that
    # version's release tarball and SHA-256, each checked in the container.
    for key, name in (("RESIDFP", "libresidfp"), ("LIBSIDPLAYFP", "libsidplayfp")):
        ver = re.search(rf'^{key}_VERSION="([\d.]+)"$', build, re.M)
        assert ver, key
        v = ver.group(1)
        assert f'{key}_URL="https://github.com/libsidplayfp/{name}/releases/download/v{v}/{name}-{v}.tar.gz"' \
            in build, key
        assert re.search(rf'^{key}_SHA256="[0-9a-f]{{64}}"$', build, re.M), key
        assert f'echo "${key}_SHA256  {name}.tar.gz" | sha256sum -c -' in build, key
    # libsidplayfp is built against that libresidfp, and both are linked in.
    assert 'RESIDFP_CFLAGS="$RESIDFP_CFLAGS" RESIDFP_LIBS="$RESIDFP_LIBS"' in build
    assert "#define HAVE_RESIDFP 1" in build
    assert "/work/prefix/lib/libsidplayfp.a \\\n    /work/prefix/lib/libresidfp.a" in build
    for f in ("COPYING", "sidwasm.cpp", "README.md"):
        assert (src / f).is_file()
    # libsidplayfp's hashlib MD5 code (MIT) is compiled in: its notice ships too.
    assert "Copyright (c) 2025 Cra3z" in (src / "hashlib-LICENSE").read_text()
    assert sorted(p.name for p in (src / "patches").glob("*.patch"))
    # Every file the patches touch carries a dated modification notice.
    for patch in (src / "patches").glob("*.patch"):
        text = patch.read_text()
        files = re.findall(r"^\+\+\+ b/(\S+)", text, re.M)
        assert files
        notices = re.findall(r"^\+ \* Modified by S\.F\. Cyris for SoniqBoom, \d{4}-\d{2}-\d{2}:", text, re.M)
        assert len(notices) == len(files), patch.name
    # The source collector bundles both releases the build pins.
    assert "for c in libresidfp:RESIDFP libsidplayfp:LIBSIDPLAYFP; do" in COLLECTOR
    for field in ("VERSION", "URL", "SHA256"):
        assert f'"$(pin "${{key}}_{field}")"' in COLLECTOR, field
    # The vendored binaries must be the ones the README records for this source.
    assert (vendor := ROOT / "soniqboom" / "frontend" / "js" / "vendor")
    assert (vendor / "sidwasm.js").read_text().startswith((src / "banner.js").read_text())
    readme = (src / "README.md").read_text()
    vendor = ROOT / "soniqboom" / "frontend" / "js" / "vendor"
    for name in ("sidwasm.js", "sidwasm.wasm"):
        digest = hashlib.sha256((vendor / name).read_bytes()).hexdigest()
        assert f"{digest}  {name}" in readme, f"{name} differs from the build recorded in sidwasm/README.md"


def test_debian_sources_come_from_the_images_release():
    # The Debian source packages are collected in a container of the same
    # release as the image's base — a base-image bump must move both.
    bases = set(re.findall(r"^FROM python:[\d.]+-slim-(\w+)", DOCKERFILE, re.M))
    assert len(bases) == 1, bases
    release = bases.pop()
    assert f"-w /w debian:{release} \\" in RELEASE
    debsrc = (ROOT / "scripts" / "collect_debian_sources.sh").read_text()
    assert f"debian:{release}" in debsrc


def test_the_source_bundle_and_builds_leave_out_unlicensed_parts():
    """Furnace's demos, instruments and wavetables state no licence: the
    source bundle drops them (a demo is only the builder's render check,
    never installed).  Of kss-drivers only MGSDRV's header is fetched —
    hash-checked — by the build and the bundle; libkss's kss-drivers
    submodule is never initialised and the other drivers are compiled out."""
    assert re.search(r'rm -rf "\$\{FURNACE_DIR:\?\}/demos" "\$\{FURNACE_DIR:\?\}/instruments" '
                     r'"\$\{FURNACE_DIR:\?\}/wavetables"', COLLECTOR)
    assert "submodule update -q --init --depth 1 extern/fmt extern/adpcm" in COLLECTOR
    kss_build = (ROOT / "soniqboom" / "native" / "kssrender" / "build.sh").read_text()
    for text in (COLLECTOR, kss_build):
        assert "kss-drivers/" in text and "/mgsdrv.h" in text
        assert "modules/kss-drivers" not in text and "submodule update --init --recursive" not in text
    assert "MGSDRV_H_SHA256" in COLLECTOR and '!= "$MGSDRV_H_SHA256"' in kss_build
    for drv in ("KINROU", "MBR143", "MPK106", "OPX4KSS"):
        assert f"-DEXCLUDE_DRIVER_{drv}" in kss_build, drv
    furnace_build = (ROOT / "soniqboom" / "native" / "furnace" / "build.sh").read_text()
    assert 'cp "$src/demos/' in furnace_build.split('if [ "${SELFTEST_DIR:-}" ]')[1]
    assert "COPY --from=builder /selftest" not in DOCKERFILE and "/selftest " not in \
        DOCKERFILE.split("FROM python:3.12-slim-trixie\n")[-1]


def test_midi_synth_libraries_leave_out_banks_of_unclear_terms():
    """libADLMIDI is built without its "grey zone" banks (game banks used
    without their authors' permission) and the source bundle leaves them
    out, with libOPNMIDI's banks other than its own MIT xg.wopn / gm.wopn;
    midirender's source pins the release archives the Dockerfile pins, and
    no MT-32 ROM is fetched anywhere."""
    build = (ROOT / "soniqboom" / "native" / "midirender" / "build.sh").read_text()
    assert "-DBUILD_NO_GREY_BANKS=ON" in build
    # libOPNMIDI's MAME YM2608 core compiles a GPL-2.0-only resampler (it can't
    # be combined with AGPL-3.0 code) and its MAME YM2612 file states no
    # licence: neither is built (libOPNMIDI builds both by default).
    assert "-DUSE_MAME_2608_EMULATOR=OFF" in build and "-DUSE_MAME_EMULATOR=OFF" in build
    assert "-DUSE_MAME_EMULATOR=ON" not in build
    assert 'fm_banks/xg.wopn' in build
    assert "fm_banks fm_banks_new/greyzone src/inst_db.cpp banks.ini" in COLLECTOR
    for bank in ("Nineko.wopn", "Tomsoft.wopn", "gems-fmlib-gmize.wopn", "gs-by-papiezak"):
        assert f"fm_banks/{bank}" in COLLECTOR, bank
    for text in (build, DOCKERFILE, COLLECTOR):
        assert not re.search(r"(?i)https?://\S*(mt32|cm32l)\S*\.(rom|bin)", text)
    assert '!= "$3"' in build or 'expected $3' in build      # (the archives' SHA-256 checked)


# ── Native installs at the Docker image's versions ──────────────────────────
INSTALL_SH = (ROOT / "install.sh").read_text()
DMG_SETUP = ROOT / "installer" / "Setup Dependencies.command"     # (not in git: the DMG's own tooling)


def _stage(name):
    """The Dockerfile stage ``name`` (up to the next FROM)."""
    return re.search(r"^FROM \S+ AS %s\n(.*?)(?=^FROM )" % name, DOCKERFILE, re.M | re.S).group(1)


def _any_fn(name):
    """install.sh's function ``name`` at any indent."""
    return re.search(r"^( *)%s\(\) ?\{.*?^\1\}$" % re.escape(name), INSTALL_SH, re.M | re.S).group(0)


def _install_fn(name):
    """The body of install.sh's function ``name``."""
    return re.search(r"^  %s\(\) \{[^\n]*\n(.*?)^  \}\n" % name, INSTALL_SH, re.M | re.S).group(1)


def test_linux_install_builds_the_images_adplug_fluidsynth_lhasa_libgme():
    """install.sh builds AdPlug / adplay, FluidSynth (+ gcem), lhasa and libgme
    from the Dockerfile's own ARG pins (read at run time, SHA-256 checked),
    from the same download URLs and with the same build options."""
    for name in ("ADPLUG_VERSION", "ADPLUG_SHA256", "ADPLAY_VERSION", "ADPLAY_SHA256",
                 "FLUIDSYNTH_VERSION", "FLUIDSYNTH_SHA256", "GCEM_COMMIT", "GCEM_SHA256",
                 "LHASA_VERSION", "LHASA_SHA256", "LIBGME_URL", "LIBGME_SHA256"):
        assert f'{name}="$(_dockerfile_arg {name})"' in INSTALL_SH, name
        assert name in _docker_args(), name
    pin_get = _install_fn("_pin_get")
    assert "sha256sum -c -" in pin_get
    stages = {"build_adplug_from_source": _stage("adplug"),
              "build_fluidsynth_from_source": _stage("fluidsynth"),
              "build_lhasa_from_source": _stage("lhasa"),
              "build_libgme_from_source": DOCKERFILE}
    for fn, stage in stages.items():
        body = _install_fn(fn)
        # every download is a _pin_get (URL + SHA-256) of a URL the image downloads
        urls = re.findall(r'_pin_get "([^"]+)"\s*\\?\s*"\$(\w+)"', body)
        assert urls, fn
        for url, sha in urls:
            if url == "$LIBGME_URL":
                assert '"$LIBGME_URL"' in stage and sha == "LIBGME_SHA256"
                continue
            assert f'"{url}"' in stage, (fn, url)
            assert f'"${sha}  ' in stage, (fn, sha)
        assert "curl" not in body, fn                       # (no unchecked download)
    # the same configure / CMake options (the install locations aside)
    opts = re.compile(r"(--(?:disable|enable|with|without)-[\w-]+(?:=[^\s\\\"]+)?"
                      r"|-D(?!CMAKE_INSTALL_|GCEM_INCLUDE_DIR)[\w-]+=[^\s\\\"]+)")
    for fn, stage in stages.items():
        body = _install_fn(fn)
        if fn == "build_libgme_from_source":
            stage = DOCKERFILE.split("ARG LIBGME_SHA256=")[1].split("rm -rf /tmp/libgme")[0]
        assert sorted(set(opts.findall(body))) == sorted(set(opts.findall(stage))), fn
        assert opts.findall(body), fn
    assert 'grep -q "GCEM_REVISION \\"${GCEM_COMMIT}\\""' in _install_fn("build_fluidsynth_from_source")
    # distribution packages only as the fallback: none in the main package lists
    main_lists = INSTALL_SH.split('if [ "$PKG" = "apt" ]; then')[1].split("# libopenmpt / openmpt123 (tracker")[0]
    for pkg in ("fluidsynth", "adplay", "lhasa", "libgme", "openmpt123"):
        assert pkg not in main_lists, pkg
    # oplvoices builds its own AdPlug, at the same pin
    assert ('ADPLUG_VERSION="$(_dockerfile_arg ADPLUG_VERSION)" ADPLUG_SHA256="$(_dockerfile_arg ADPLUG_SHA256)"'
            in INSTALL_SH)


def _chain(body):
    """The commands of install.sh's ``if ( … ) >"$T.log"`` build chain in
    ``body``, as one line with quoted text and ``{ …; }`` groups left out."""
    m = re.search(r"if \( (.*?)\) >\"\$T\.log\" 2>&1", body, re.S)
    assert m, body[:200]
    lines = m.group(1).split("\n")
    assert all(ln.rstrip().endswith("\\") for ln in lines[:-1]), "a step outside the && chain"
    text = re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", '""', " ".join(ln.rstrip(" \\") for ln in lines))
    text = re.sub(r"\$\([^()]*\)", "", text)
    return re.sub(r"\{[^{}]*\}", "{}", text)


def test_linux_install_builds_the_images_libopenmpt_uade_sc68():
    """install.sh builds libopenmpt / openmpt123, uade (with bencodetools and
    libzakalwe) and sc68 from the Dockerfile's own pins (read at run time),
    the archive SHA-256 checked before anything is built, each step's failure
    failing the build (an ``&&`` chain: errexit is ignored inside an ``if``
    condition), and with the image's build options and fixes."""
    for name in ("LIBOPENMPT_VERSION", "LIBOPENMPT_SHA256", "UADE_URL", "UADE_SHA256",
                 "BENCODETOOLS_REF", "LIBZAKALWE_REF", "BENCODETOOLS_COMMIT", "LIBZAKALWE_COMMIT",
                 "SC68_URL", "SC68_SHA256"):
        assert f'{name}="$(_dockerfile_arg {name})"' in INSTALL_SH, name
        assert name in _docker_args(), name
    assert not re.search(r"\(\s*set -e\s*(?:\n|;)", INSTALL_SH)      # (no errexit-in-if)
    uade_stage = DOCKERFILE.split("ARG UADE_SHA256=")[1].split("rm -rf /tmp/bt")[0]
    sc68_stage = DOCKERFILE.split("ARG SC68_SHA256=")[1].split("rm -rf /tmp/sc68.tar.gz")[0]
    stages = {"build_libopenmpt_from_source": _stage("openmpt"),
              "build_uade_from_source": uade_stage,
              "build_sc68_from_source": sc68_stage}
    for fn, stage in stages.items():
        body = _install_fn(fn)
        # the first step: the archive's download and SHA-256 check
        first = re.search(r'if \( (?:_hardening \\\s*&& )?_pin_get "([^"]+)"\s*\\?\s*"\$(\w+)"', body)
        assert first, fn
        url, sha = first.groups()
        assert f'"{url}"' in stage, (fn, url)
        assert f'"${sha}  ' in stage, (fn, sha)
        assert "curl" not in body, fn                       # (no unchecked download)
        assert ";" not in _chain(body).replace("; {}", ""), fn
        assert "||" not in _chain(body), fn                 # (no step's failure ignored)
    # each installs through a staging directory, after a marker that the failure
    # path reads (before it, an installed copy is left as it is; after it, removed)
    for fn in stages:
        body = _install_fn(fn)
        assert 'make install DESTDIR="$T/stage"' in body, fn
        assert body.index(': >"$T/.touched"') < body.index("_root "), fn
        assert re.search(r'\[ -e "\$T/\.touched" \]', body), fn
    for fn in ("build_uade_from_source", "build_sc68_from_source"):
        assert '_install_staged "$T/stage"' in _install_fn(fn), fn
    # the versions install.sh reads from the image's uade / sc68 URLs
    assert _resolve_install_sh("$(_uade_version)") == re.search(
        r"/uade-([\d.]+)\.tar", _docker_args()["UADE_URL"]).group(1) == "3.05"
    assert _resolve_install_sh("$(_sc68_version)") == re.search(
        r"/sc68-([\d.]+)\.tar", _docker_args()["SC68_URL"]).group(1) == "2.2.1"
    # --clean removes the lists' files and only the openmpt123 linking this libopenmpt
    assert '_remove_listed "$f" "$name"' in INSTALL_SH
    assert "openmpt123 (libopenmpt)" in INSTALL_SH.split("--clean/--rebuild affect ONLY")[1].split("EOF")[0]
    # uade's helper libraries at the image's git refs, from the same repositories
    uade = _install_fn("build_uade_from_source")
    for ref, repo in (("BENCODETOOLS_REF", "https://gitlab.com/heikkiorsila/bencodetools.git"),
                      ("LIBZAKALWE_REF", "https://gitlab.com/hors/libzakalwe.git")):
        assert re.search(r'--branch "\$%s"\s*\\\s*%s' % (ref, re.escape(repo)), uade), ref
        assert repo in uade_stage and f'checkout -q "${ref}"' in uade_stage, ref
        commit = ref.replace("_REF", "_COMMIT")
        assert re.search(r'clone -q --depth 1 --branch "\$%s"\s*\\\s*%s "\$T/(\w+)" \\\s*&& _at_commit "\$T/\1" "\$%s"'
                         % (ref, re.escape(repo), commit), uade), commit
        assert f'"$(arg {commit})"' in (ROOT / "scripts/collect_third_party_sources.sh").read_text(), commit
    # the same configure options (libopenmpt: without the image's sound-card outputs)
    opts = re.compile(r"--(?:disable|enable|with|without)-[\w-]+(?:=[^\s\\\"]+)?")
    for fn, stage in stages.items():
        ours, image = set(opts.findall(_install_fn(fn))), set(opts.findall(stage))
        if fn == "build_libopenmpt_from_source":
            image = image - {"--with-portaudio", "--with-pulseaudio"} | {"--without-portaudio", "--without-pulseaudio"}
            assert "--with-sndfile" in ours                 # (openmpt123's WAV writer)
        assert ours == image, (fn, ours ^ image)
    # sc68: the image's three fixes (its CFLAGS, with -std=gnu17 for GCC 15+)
    sc68 = _install_fn("build_sc68_from_source")
    for fix in re.findall(r"-e 's/#if @HAVE_\w+@/#if [01]/'", sc68_stage) + [
            "sed -i 's/-O3/-O1/g'", "config.guess", "config.sub", "--build="]:
        assert fix in sc68, fix
    image_cflags = re.search(r'CFLAGS="([^"]+)"', sc68_stage).group(1).split()
    assert re.search(r'CFLAGS="([^"]+)"', sc68).group(1).split() == ["-std=gnu17"] + image_cflags
    assert len(re.findall(r"-e 's/#if @HAVE_\w+@", sc68)) == 6
    # libopenmpt in its own prefix, which the server's ctypes loads look in first
    assert 'SB_LIB_PREFIX="/usr/local/lib/soniqboom"' in INSTALL_SH
    assert 'LIBOPENMPT_PREFIX="$SB_LIB_PREFIX/libopenmpt"' in INSTALL_SH
    assert '--libdir="$LIBOPENMPT_PREFIX/lib"' in _install_fn("build_libopenmpt_from_source")
    pinned = "/usr/local/lib/soniqboom/libopenmpt/lib/libopenmpt.so.0"
    assert f'PINNED_LINUX_LIB = "{pinned}"' in (ROOT / "soniqboom/core/openmpt_vu.py").read_text()
    meta = (ROOT / "soniqboom/core/metadata.py").read_text()
    assert "cands = [PINNED_LINUX_LIB, " in meta


def test_linux_clean_removes_only_what_install_sh_installed():
    """``--clean`` on Linux removes uade, sc68, lhasa and libgme by the file
    lists their staged installs write, and openmpt123 / adplay / fluidsynth
    only when they link install.sh's own prefix; a same-named file in no list
    (the user's own, an older install.sh's) is left and named.  uade is built
    and installed into the build directory first, so a failed rebuild leaves
    the installed copy alone, and its library path names only its prefix."""
    clean = INSTALL_SH.split("\n_clean_renderers(){\n")[1].split("\n}\n")[0]
    loop = re.search(r'  local renderers="(zxtune123 .*?)"', clean, re.S).group(1)
    for name in ("uade123", "sc68", "adplay", "fluidsynth", "lha", "openmpt123"):
        assert name not in loop.split(), name               # (not by name alone)
    assert 'if [ "$(uname -s)" = "Linux" ]; then bindir=/usr/local/bin' in clean   # (never Linuxbrew's bin)
    owned = dict(o.split(":") for o in re.search(r"for own in ([^;]+);", clean).group(1).split())
    assert owned == {"openmpt123": "libopenmpt", "adplay": "adplug", "fluidsynth": "fluidsynth"}
    for var, sub in (("LIBOPENMPT_PREFIX", "libopenmpt"), ("ADPLUG_PREFIX", "adplug"),
                     ("FLUIDSYNTH_PREFIX", "fluidsynth")):
        assert f'{var}="$SB_LIB_PREFIX/{sub}"' in INSTALL_SH, sub   # (the prefix that binary links)
    assert '*"$SB_LIB_PREFIX/${own#*:}/"*)' in clean
    # every install list is removed (no fixed set of names); nothing by name or glob
    assert re.search(r'for f in "\$SB_LIB_PREFIX"/\*\.files; do\n.*?_remove_listed "\$f" "\$name"', clean, re.S)
    assert "local libs=" not in clean and "rm -f $libs" not in clean
    linux = clean.split('if [ "$(uname -s)" = "Linux" ]; then\n    local own')[1]
    assert "_clean_bundled_siblings" not in linux and '"$bin" 2>/dev/null || {' not in linux.split("for own in")[0]
    assert 'if [ "$(uname -s)" = "Linux" ]; then :\n    elif [ -L "$bin" ]; then' in clean   # (by name on macOS only)
    # the renderers, the SID chain and the vendored binaries: staged, listed
    put = _any_fn("_put_bin")
    assert put.index('_install_staged "$st/stage" "$n"') > put.index('[ "$2" = /usr/local/bin ]')
    assert '_drop_listed "$st" "$n"' in put
    for b, v in (("kssrender", "KSS"), ("dsfrender", "DSF"), ("milkyrender", "MILKY"),
                 ("mlrender", "ML"), ("mdxrender", "MDX")):
        assert f'_put_bin "${v}_TMP/{b}" "${v}_DEST" && {v}_BUILT=1' in INSTALL_SH, b
        assert f'command -v {b} &>/dev/null \\\n    && _own "$(command -v {b})"' in INSTALL_SH, b
    assert '_put_bin "$tmp/$bin" "$dest" && built=1' in _any_fn("_install_native")
    assert 'command -v "$bin" &>/dev/null && _own "$(command -v "$bin")"' in _any_fn("_install_native")
    assert '_put_bin "$PSG_TMP/psgplay/psgplay" "$PSG_DEST"' in INSTALL_SH
    assert 'command -v psgplay &>/dev/null && _own "$(command -v psgplay)"' in INSTALL_SH
    assert '_put_bin "$ZXBIN" /usr/local/bin' in INSTALL_SH
    assert 'command -v zxtune123 &>/dev/null && _own "$(command -v zxtune123)"' in INSTALL_SH
    sid = _any_fn("_sid_build")
    assert 'make install DESTDIR="$SID_TMP/stage-$dir"' in sid and "$SID_SUDO make install" not in sid
    assert '_install_staged "$SID_TMP/stage-$dir" "${dir%-*}"' in sid
    assert ('if [ -e /usr/local/bin/sidplayfp ] && ! _listed /usr/local/bin/sidplayfp; then\n'
            '    info "sidplayfp at /usr/local/bin is in no install list') in INSTALL_SH
    # unlisted leftovers named: 2.5.0's uade headers, the SID chain's files, the renderers
    scan = clean.split("for f in /usr/local/bin/uade123")[1].split("    done\n")[0]
    for w in ("/usr/local/include/bencodetools", "/usr/local/include/zakalwe", "/usr/local/lib/libsidplayfp.*",
              "/usr/local/lib/libresidfp.*", "/usr/local/include/sidplayfp", "/usr/local/bin/stilview",
              "/usr/local/lib/pkgconfig/libsidplayfp.pc", '$(for name in $renderers; do echo "/usr/local/bin/$name"'):
        assert w in scan, w
    for fn, name in (("build_uade_from_source", "uade"), ("build_sc68_from_source", "sc68"),
                     ("build_lhasa_from_source", "lhasa"), ("build_libgme_from_source", "libgme")):
        body = _install_fn(fn)
        assert f'_install_staged "$T/stage" {name}' in body, fn
        assert body.index(': >"$T/.touched"') < body.index("_install_staged"), fn
        assert f'_drop_listed "$T" {name}' in body, fn
        assert "_root install" not in body and "_root cmake" not in body and "_root make" not in body, fn
    assert re.search(r'for f in /usr/local/bin/uade123 /usr/local/bin/sc68 /usr/local/bin/lha '
                     r'/usr/local/lib/libgme\.so\.\* \\\n\s+/usr/local/lib/libbencodetools\.so '
                     r'/usr/local/lib/libzakalwe\.so /usr/local/bin/bencat \\\n', clean)
    assert '        _listed "$f" || left="$left $f"' in clean
    help_text = INSTALL_SH.split("--clean/--rebuild affect ONLY")[1].split("EOF")[0]
    assert "is left and named" in help_text
    # a re-install first removes the files of the one it replaces
    staged = _install_fn("_install_staged")
    assert staged.index("_remove_listed") < staged.index("_copy_tree")
    # uade: helpers and uade into the build directory, then the swap
    uade = _install_fn("build_uade_from_source")
    _chain(uade)                                             # (still one && chain)
    pre = uade[:uade.index(': >"$T/.touched"')]
    assert "_root" not in pre and "rm -rf" not in pre
    assert '--package-prefix="$T/h"' in pre and '--lib-path="$UADE_PREFIX/lib"' in pre
    assert 'make install PREFIX="$H"' in pre and 'H="$T/h$UADE_PREFIX"' in uade
    assert '--libzakalwe-prefix="$UADE_PREFIX" --bencode-tools-prefix="$UADE_PREFIX"' in pre
    assert 'LDFLAGS="-L$H/lib"' in pre
    assert ('_rpath_only "$UADE_PREFIX/lib" "$T/stage/usr/local/bin/uade123" '
            '"$T/stage/usr/local/lib/uade/uadecore"') in pre
    post = uade[uade.index(': >"$T/.touched"'):]
    assert post.index('_root rm -rf "$UADE_PREFIX"') < post.index('_copy_tree "$H" "$UADE_PREFIX"')
    # an LD_LIBRARY_PATH naming another libopenmpt / libadplug doesn't fail a good build
    at = _install_fn("_at_commit")
    assert 'h="$(git -C "$1" rev-parse HEAD)" || return 1' in at and '[ "$h" = "$2" ] && return 0' in at
    for fn in ("_openmpt_pinned", "_adplay_pinned"):
        body = _install_fn(fn)
        assert "env -u LD_LIBRARY_PATH ldd" in body and not re.search(r"\$\(ldd ", body), fn
    for fn in ("_openmpt_pinned", "_fluidsynth_pinned"):
        assert 'v="$(env -u LD_LIBRARY_PATH "$1" --version' in _install_fn(fn), fn
    assert 'l="$(readelf -d "/usr/local/bin/$2"' in _install_fn("_drop_own")
    # an unlisted copy in /usr/local isn't taken as installed: it is rebuilt (and listed)
    for b, fn in (("lha", "_lha_pinned"), ("uade123", "_uade_pinned"), ("sc68", "_sc68_pinned")):
        assert (f'if {{ _p="$(command -v {b} 2>/dev/null)"; {fn} "$_p" && _kept "$_p"; }} \\\n'
                f'        || {{ {fn} /usr/local/bin/{b} && _listed /usr/local/bin/{b}; }}; then') in INSTALL_SH, b
    assert 'if [ -n "$LIBGME_VERSION" ] && _listed "/usr/local/lib/libgme.so.${LIBGME_VERSION}"' in INSTALL_SH


def _bash_fns(text, names, root):
    """install.sh's top-level / Linux-section functions ``names``, with
    /usr/local moved under ``root``."""
    out = []
    for n in names:
        m = re.search(r"^( *)%s\(\) ?\{.*?^\1\}$" % re.escape(n), text, re.M | re.S)
        assert m, n
        out.append(m.group(0).replace("/usr/local", root))
    return "\n".join(out)


def test_install_lists_behaviour(tmp_path):
    """The install lists, run: a staged install lists its files and the
    directories it made; a re-install replaces them; removal leaves a
    directory something else put a file in; ``_listed`` finds an entry in
    any list, also with big lists under pipefail; ``_rpath_only`` accepts
    only the one directory."""
    import subprocess
    root = str(tmp_path / "usr/local")
    fns = _bash_fns(INSTALL_SH, ["_remove_listed", "_listed", "_kept", "_install_staged",
                                 "_drop_listed", "_rpath_only", "_own", "_put_bin",
                                 "_clean_bundled_siblings", "_clean_renderers"], root)
    script = f"""set -euo pipefail
SB_LIB_PREFIX="{root}/lib/soniqboom"
_root() {{ "$@"; }}
sudo() {{ "$@"; }}
_copy_tree() {{ ( cd "$1" && tar cf - . ) | tar xf - -C "$2"; }}
{fns}
mkdir -p "{root}/bin" "{root}/lib" "{root}/share/man"
S="{tmp_path}/s1"; mkdir -p "$S{root}/bin" "$S{root}/share/xd/y" "$S{root}/share/man/man1"
echo a >"$S{root}/bin/x"; echo b >"$S{root}/share/xd/y/data"; echo c >"$S{root}/share/man/man1/x.1"
_install_staged "$S" x
cat "$SB_LIB_PREFIX/x.files"; echo ---
echo mine >"{root}/share/man/man1/mine.1"           # (someone else's file in a listed directory)
S="{tmp_path}/s2"; mkdir -p "$S{root}/bin"; echo a2 >"$S{root}/bin/x"
_install_staged "$S" x                                # (re-install: the old files go first)
cat "$SB_LIB_PREFIX/x.files"; echo ---
[ ! -e "{root}/share/xd" ] && echo old-gone
for i in $(seq 1 4000); do echo "{root}/share/pad/$i"; done >"$SB_LIB_PREFIX/a.files"
for i in $(seq 1 4000); do echo "{root}/share/pad2/$i"; done >"$SB_LIB_PREFIX/z.files"
echo "{root}/bin/early" >>"$SB_LIB_PREFIX/a.files"
for n in 1 2 3 4 5 6 7 8 9 10; do _listed "{root}/bin/early" || echo MISSED; done
_listed "{root}/bin/x" && echo listed-x
_listed "{root}/bin/none" || echo unlisted-none
_kept /usr/bin/x && _kept "{root}/bin/x" && ! _kept "{root}/bin/none" && echo kept-ok
_remove_listed "$SB_LIB_PREFIX/x.files" x
[ ! -e "{root}/bin/x" ] && [ -e "{root}/share/man/man1/mine.1" ] && echo removed-x-kept-mine
readelf() {{ printf ' 0x1d (RUNPATH)            Library runpath: [%s]\n' "$RP"; }}
RP=/opt/p/lib; _rpath_only /opt/p/lib f && echo rp1
RP=/opt/p/lib:/opt/p/lib; _rpath_only /opt/p/lib f && echo rp2
RP=/opt/p/lib:/tmp/x/lib; _rpath_only /opt/p/lib f || echo rp3
RP=; _rpath_only /opt/p/lib f || echo rp4
echo ---
# _put_bin + --clean on Linux: install.sh's files go, same-named ones in no list stay, named
rm -f "$SB_LIB_PREFIX/a.files" "$SB_LIB_PREFIX/z.files"
PLATFORM=linux; DATA_DIR="{tmp_path}/data"
uname() {{ echo Linux; }}; info() {{ echo "I:$*"; }}; warn() {{ echo "W:$*"; }}
B="{tmp_path}/build"; mkdir -p "$B" "{root}/include/zakalwe" "{root}/include/sidplayfp"
printf 'k' >"$B/kssrender"; printf 's' >"$B/sidmix"
_own "{root}/bin/kssrender" || echo own-no-unlisted
echo old >"{root}/bin/kssrender"                    # (an older install.sh's: adopted)
_put_bin "$B/kssrender" "{root}/bin" && _put_bin "$B/sidmix" "{root}/bin"
_own "{root}/bin/kssrender" && _own /usr/bin/kssrender && echo own-yes
[ "$(cat "{root}/bin/kssrender")" = k ] && [ -x "{root}/bin/kssrender" ] && echo put-ok
S="{tmp_path}/s3"; mkdir -p "$S{root}/lib" "$S{root}/include/sidplayfp"
echo l >"$S{root}/lib/libsidplayfp.so.6.0.2"; echo h >"$S{root}/include/sidplayfp/sidplayfp.h"
_install_staged "$S" libsidplayfp
printf '#!/bin/sh\n' >"{root}/bin/sidplayfp"; echo mine >"{root}/lib/libsidplayfp.so.99"
echo z >"{root}/include/zakalwe/zakalwe.h"; echo mine >"{root}/include/sidplayfp/mine.h"
echo u >"{root}/bin/psgplay"
PLATFORM=macos; _own "{root}/bin/psgplay" && echo own-macos
set +eu; _clean_renderers 2>&1; set -eu
ls "{root}/bin" "{root}/lib" "{root}/include/sidplayfp"
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    first, second, rest, clean = r.stdout.split("---\n")
    assert sorted(first.split()) == sorted([f"{root}/bin/x", f"{root}/share/xd/y/data",
                                            f"{root}/share/man/man1/x.1", f"{root}/share/xd/",
                                            f"{root}/share/xd/y/", f"{root}/share/man/man1/"])
    assert second.split() == [f"{root}/bin/x"]          # (man1 now holds mine.1: not made by x)
    assert rest.split() == ["old-gone", "listed-x", "unlisted-none", "kept-ok",
                            "removed-x-kept-mine", "rp1", "rp2", "rp3", "rp4"]
    assert [ln for ln in clean.split() if ln.startswith(("own-", "put-"))] == [
        "own-no-unlisted", "own-yes", "put-ok", "own-macos"]
    left = next(ln for ln in clean.splitlines() if ln.startswith("W:  left "))
    named = left.split(":", 2)[2].split()
    assert sorted(named) == sorted([f"{root}/include/zakalwe/", f"{root}/lib/libsidplayfp.so.99",
                                    f"{root}/include/sidplayfp/", f"{root}/bin/sidplayfp",
                                    f"{root}/bin/psgplay"]), named
    for name in ("kssrender", "sidmix", "libsidplayfp"):
        assert f"I:  removed {name} (the files its install list names)" in clean, name
    rest_files = clean.split("I:cleaned ")[1].split()
    assert "kssrender" not in rest_files and "sidmix" not in rest_files and "libsidplayfp.so.6.0.2" not in rest_files
    assert {"sidplayfp", "psgplay", "libsidplayfp.so.99", "mine.h"} <= set(rest_files), rest_files
    assert "sidplayfp.h" not in rest_files


def test_deploy_names_the_switch_for_cpus_without_zxtune():
    """The image stops on a CPU zxtune123 and sunvoxrender have no build for
    (only ``ALLOW_MISSING_RENDERERS=1`` lets it finish; ``SLIM=1`` doesn't
    skip them): DEPLOY.md says so where it names the supported CPUs."""
    arches = set(re.findall(r"(\w+)\) ZXARCH=", DOCKERFILE))
    assert arches and arches <= {"x86_64", "aarch64", "arm64", "amd64"}, arches
    note = re.search(r'\{ echo "NOTE: no zxtune123 prebuilt[^}]*\}', DOCKERFILE).group(0)
    assert '[ "$ALLOW_MISSING_RENDERERS" = 1 ] || exit 1' in note
    sunvox = (ROOT / "soniqboom/native/sunvoxrender/build.sh").read_text()
    assert re.search(r'\*\) echo "build\.sh: no SunVox Library build for \$\(uname -m\)" >&2; exit 1', sunvox)
    assert set(re.findall(r"^  ([\w|]+)\)\s+arch=", sunvox, re.M)) == {"x86_64|amd64", "aarch64|arm64"}
    deploy = (ROOT / "DEPLOY.md").read_text()
    para = deploy.split("The image is for **64-bit**")[1].split("\n\n")[0]
    for word in ("`sunvoxrender`", "`zxtune123`", "ALLOW_MISSING_RENDERERS=1", "SunVox projects", "PSF family"):
        assert word in para, word
    assert "SLIM" not in para


def _brew_minimums(text, resolve):
    """{formula: minimum} of the _brew_at_least calls in ``text``."""
    out = {}
    for formula, expr in re.findall(r'^\s*_brew_at_least (\S+)\s+"([^"]*)"', text, re.M):
        out[formula] = resolve(expr)
    return out


def _resolve_install_sh(expr):
    """An install.sh minimum-version expression, evaluated with install.sh's
    own helper functions (bash) against this Dockerfile."""
    import subprocess
    helpers = "\n".join(ln for ln in INSTALL_SH.splitlines()
                        if re.match(r"_(dockerfile_arg|libgme_version|uade_version|sc68_version)\(\)", ln))
    out = subprocess.run(["bash", "-c", f'SCRIPT_DIR="$1"\n{helpers}\nprintf %s "{expr}"', "x", str(ROOT)],
                         capture_output=True, text=True, check=True)
    return out.stdout


def _shared_block(text):
    return re.search(r"^# >>> brew-min-version.*?^# <<< brew-min-version$", text, re.M | re.S).group(0)


def test_version_comparison_of_the_minimum_versions():
    """install.sh's ``_ver_lt`` (shared with the DMG's setup script)."""
    import subprocess
    cases = [("2.3.3", "2.4", True), ("2.4", "2.4", False), ("2.4.0", "2.4", False),
             ("2.4", "2.4.1", True), ("2.6.3", "2.6.4", True), ("2.10", "2.9", False),
             ("2.9", "2.10", True), ("0.8.10", "0.8.9", False), ("1.5.0_1", "1.5.0", False),
             ("1.4.3_2", "1.5.0", True), ("3.05", "3.05", False), ("0.7", "0.6.6", False)]
    script = "set -euo pipefail\n" + _shared_block(INSTALL_SH) + "\n" + "\n".join(
        f'if _ver_lt "{a}" "{b}"; then echo lt; else echo ge; fi' for a, b, _ in cases)
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout.split()
    assert out == ["lt" if lt else "ge" for _, _, lt in cases]


def test_macos_minimum_versions_are_the_images():
    """install.sh upgrades a Homebrew formula older than the version the
    Docker image builds — every formula it installs that the image pins."""
    mins = _brew_minimums(INSTALL_SH, _resolve_install_sh)
    args = _docker_args()
    assert mins == {
        "adplug": args["ADPLUG_VERSION"], "adplay": args["ADPLAY_VERSION"],
        "fluid-synth": args["FLUIDSYNTH_VERSION"], "lhasa": args["LHASA_VERSION"],
        "game-music-emu": re.search(r"/download/([\d.]+)/libgme-", args["LIBGME_URL"]).group(1),
        "libopenmpt": args["LIBOPENMPT_VERSION"],
        "uade": re.search(r"/uade-([\d.]+)\.tar", args["UADE_URL"]).group(1),
        "sc68": re.search(r"/sc68-([\d.]+)\.tar", args["SC68_URL"]).group(1),
        "flac": "1.5.0",
    }
    assert all(mins.values())
    assert "brew upgrade\n" not in INSTALL_SH and not re.search(r"brew upgrade\s*(\|\||;|$)", INSTALL_SH, re.M)
    assert 'brew upgrade "$f"' in _shared_block(INSTALL_SH)


def test_dmg_setup_installs_install_shs_homebrew_set_at_the_same_minimums():
    import pytest
    if not DMG_SETUP.is_file():
        pytest.skip("installer/ (the DMG tooling) is not in this tree")
    dmg = DMG_SETUP.read_text()
    assert _shared_block(dmg) == _shared_block(INSTALL_SH)
    table = dict(re.findall(r'^\s+"([\w@.+-]+) ([\d.]+)"$', dmg.split("MINIMUM_VERSIONS=(")[1].split(")")[0], re.M))
    assert table == _brew_minimums(INSTALL_SH, _resolve_install_sh)
    macos = INSTALL_SH.split('if [ "$PLATFORM" = "macos" ]; then\n\n  section "Homebrew"')[1] \
                      .split('elif [ "$PLATFORM" = "linux" ]; then')[0]
    renderers = set(re.findall(r"brew install ([\w@.+-]+)", macos)) - {"python@3.12", "pkgconf"}
    offered = set(re.findall(r'^\s+"([\w@.+-]+)\|', dmg, re.M)) | {"ffmpeg"}
    assert renderers <= offered, renderers - offered
    assert 'brew install ffmpeg' in dmg
    package = ROOT / "installer" / "package.sh"         # (the DMG's README.txt lists the same set)
    if package.is_file():
        readme = package.read_text().split("What gets installed:")[1].split("3. LAUNCH")[0]
        assert set(re.findall(r"^   - ([\w@.+-]+)", readme, re.M)) == offered


def test_the_adplug_source_bundle_leaves_out_its_test_music():
    """AdPlug's release tarball carries game-music test files (test/testmus:
    Westwood, SSI, …) no build uses; the source bundle leaves its test/
    folder out, like Debian's 2.4+dfsg, and keeps the .tar.bz2 form."""
    assert re.search(r'fetch_pruned "https://github\.com/adplug/adplug/[^\n]*\\\n[^\n]*'
                     r'"adplug-\$\{ADPLUG_VERSION\}\.tar\.bz2" adplug [^\n]* test\n', COLLECTOR)
    assert '*.tar.bz2) tar -C "$dir" -cjf' in COLLECTOR
    assert 'tar -xf "$dl" -C "$dir"' in COLLECTOR

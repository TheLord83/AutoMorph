from pathlib import Path
import yaml
import os
import re
from downloader import Downloader
from morphe import Morphe
from dotenv import load_dotenv
from logger import logger_init
import dispatcher
import time
import sys
import apkpure_fetcher
import logging
import manager
import mirror
import json
from version_path import version_slug
try:
    from migrate_config_yaml import migrate_all as migrate_config_and_options
except ImportError:
    migrate_config_and_options = None

logger = logging.getLogger(__name__)

def main(project_root: Path, conf: dict) -> None:
    start_time = time.perf_counter()
    patch_success = {}
    patch_failures = {}
    patched = {}
    mirror_success = {}
    mirror_executed = False
    init_completed = False
    patch_executed = False

    interrupted = False
    try:
        original_dir, patched_dir, striplibs, detailed_app_list, repo_details, low_spec_mode, max_original_packages, max_patched_packages, global_arch = init(project_root, conf)
        endpoints = dispatcher.resolve_tunnel_endpoints(conf)
        base_url = endpoints[0]['base_url']
        init_completed = True
        force = False

        state_dir = project_root / "tools" / "automorph-data" / "state"
        patched_json = state_dir / "patched.json"
        index_file = state_dir / "index-v2.json"

        if not patched_json.is_file():
            manager.remake_patched(project_root, base_url, patched_json, patched_dir)

        patched_data = {}
        if patched_json.is_file():
            try:
                with open(patched_json, "r", encoding="utf-8") as f:
                    patched_data = json.load(f) or {}
            except (OSError, json.JSONDecodeError):
                logger.warning("[!] Failed to read patched.json; treating as empty.")

        target_pkg = os.getenv("TARGET_PACKAGE") or (sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else None)
        target_ver = os.getenv("TARGET_VERSION") or None
        local_only = os.getenv("LOCAL_ONLY") == "true"

        if target_ver and not target_pkg:
            logger.warning("[!] TARGET_VERSION ignored because TARGET_PACKAGE is not set.")
            target_ver = None

        if target_pkg:
            force = True

            if target_pkg in detailed_app_list:
                target_repos = detailed_app_list[target_pkg]['repos']
                detailed_app_list = {target_pkg: detailed_app_list[target_pkg]}
                repo_details = {r: details for r, details in repo_details.items() if r in target_repos}
            else:
                logger.warning(f"[!] Target package '{target_pkg}' not found in configured apps list.")
        
        mirror_packages = {name: details for name, details in detailed_app_list.items() if mirror.is_mirror_package(details)}
        patch_packages = {name: details for name, details in detailed_app_list.items() if name not in mirror_packages}

        package_version_req, enabled_patches = {}, {}
        downloader = Downloader(original_dir, project_root)
        if patch_packages:
            morphe = Morphe(project_root, original_dir, patch_packages, repo_details, low_spec_mode, force, base_url, patched_data)
            result = morphe.package_req_main()
            if result:
                package_version_req, enabled_patches = result
        else:
            morphe = None
        sources = project_root / "tools" / "automorph-data" / "app_sources.yaml"

        if package_version_req:
            if target_pkg and target_ver and target_pkg in detailed_app_list:
                download_list = make_download_list(target_pkg, detailed_app_list, package_version_req, target_ver, downloader)

            else:
                download_list = check_patched_version(package_version_req, patched_dir, sources, force, detailed_app_list, morphe)

            if target_pkg:
                download_list = {k: v for k, v in download_list.items() if k == target_pkg}
        else:
            download_list = {}

        # Mirrors run on their own: no patch repositories, no Morphe, no cleaner.
        mirror_candidates = {name: details for name, details in mirror_packages.items()
                             if not target_pkg or name == target_pkg}
        for package_name, details in mirror_candidates.items():
            logger.info(f"\n[*] Mirror package: {package_name}")
            try:
                changed, reason = mirror.mirror_apk(package_name, details, base_url, patched_dir, state_dir)
                if changed:
                    logger.info(f" └── [✓] {reason}")
                    mirror_success[package_name] = reason
                    mirror_executed = True
                else:
                    logger.info(f" └── [=] {reason}")
                if changed:
                    mirror_executed = True
            except Exception as exc:
                logger.error(f" └── [✗] Mirror failed for {package_name}: {exc}", exc_info=True)
                patch_failures[package_name] = {'target_versions': [], 'arch': details.get('override_arch'), 'scanned_repos': {}, 'applied_repos': [], 'attempts': [{'stage': 'Mirror', 'reason': str(exc)}]}

        for package_name, details in download_list.items():
            scanned_repos = detailed_app_list[package_name]['repos']
            result, attempt_details, patched_details = patch_piepline(package_name, details, downloader, morphe, enabled_patches, patched_dir, striplibs, force, local_only)            

            resolved_applied = list(patched_details['repos']) if patched_details['repos'] else list(scanned_repos)
                
            if not result:
                logger.warning(f"[✗] Skipping {package_name}: patching could not be completed.")      
                raw_targets = details.get('target_versions', {})
                target_version_list = [v['version_str'] for v in raw_targets.values()] if isinstance(raw_targets, dict) else list(raw_targets)
                patch_failures[package_name] = {'target_versions': target_version_list, 'arch': details.get('arch', None), 'scanned_repos': scanned_repos, 'applied_repos': resolved_applied, 'attempts': attempt_details}
                continue       

            patch_success[package_name] = {'dest': patched_details['output_dest'], 'arch': details.get('arch', None), 'scanned_repos': scanned_repos, 'applied_repos': resolved_applied, 'strategy': patched_details['strat'], 'attempt': patched_details['attempt'], 'attempts': attempt_details}
            
            if patched_details['attempt'] is not None:
                patched_details['scanned_repos'] = scanned_repos
                patched[package_name] = patched_details
                patch_executed = True
    
    except KeyboardInterrupt:
        interrupted = True
        logger.critical("\n[!] Execution cancelled by user (SIGINT).")
        sys.exit(130)

    finally:
        if init_completed and not interrupted:
            duration_seconds = time.perf_counter() - start_time

            if patch_executed:
                manager.main(patched, morphe.repo_details, morphe.detailed_package_list, base_url, morphe.morphe_location, state_dir, morphe.enabled_patches_per_app)

            # Only patched apps have original/patched build folders to trim; a
            # mirror package keeps one APK in its own folder and is never cleaned.
            if patch_executed:
                manager.clean(max_original_packages, max_patched_packages, original_dir, patched_dir, patched_json)
            # Mirrors are not rebuilt every night: only when the pipeline wrote a
            # new mirror build does the feed need a pass. The rest of the run
            # would otherwise re-read every APK manifest for nothing.
            if patch_executed or mirror_executed or not index_file.is_file():
                manager.build_all_jsons(state_dir, patched_json, base_url)

            dispatcher.main(
                patch_success,
                patch_failures,
                duration=duration_seconds,
                dry_run=False,
                project_root=project_root,
                build_flags={"striplibs": striplibs, "architecture": global_arch, "low_spec_mode": low_spec_mode},
            )

def init(project_root: Path, conf: dict) -> tuple:
    original_dir, patched_dir = make_paths(project_root, conf)
    check_env(project_root)
    striplibs, detailed_app_list, repo_details, low_spec_mode, max_original_packages, max_patched_packages, global_arch = parse_yaml(conf)
    return original_dir, patched_dir, striplibs, detailed_app_list, repo_details, low_spec_mode, max_original_packages, max_patched_packages, global_arch
    
def make_paths(project_root: Path, conf: dict) -> tuple[Path, Path]:

    def resolve_path(raw_path: Path) -> Path:
        if raw_path.is_absolute():
            return raw_path
        return (project_root / raw_path).resolve()

    original_dir = resolve_path(Path(conf.get("unpatched_app_location", "apps/original")))
    patched_dir = resolve_path(Path(conf.get("patched_app_location", "apps/patched")))
    
    for dir in [original_dir, patched_dir]:
        dir.mkdir(parents=True, exist_ok=True)

    return original_dir, patched_dir

def check_env(project_root: Path):
    try:
        env_file = project_root / ".env"

        if env_file.exists():
            load_dotenv(dotenv_path=env_file)
        else:
            load_dotenv()

    except PermissionError as e:
        logger.error(f"PermissionError loading .env: {e}")
    except Exception as e:
        logger.error(f"Failed to load environment file: {e}")

    if not os.getenv("SMTP_USERNAME") or not os.getenv("SMTP_PASSWORD"):
        logger.warning(f"[*] No SMTP_USERNAME, or SMTP_PASSWORD specified in enviroment. Unable to send email.")

def parse_yaml(conf: dict) -> tuple: 
    low_spec_mode = conf.get("low_spec_mode", False)
    striplibs = conf["striplibs"]
    max_original_packages = conf.get('max_original_packages')
    max_patched_packages = conf.get('max_patched_packages')
    global_arch = conf.get("architecture", None)
    detailed_app_list = {}
    repo_details = {}

    for package in conf.get("packages") or []:

        if not package:
            continue

        aliase_map = {}
        reps = {}
        package_name = package.get('package_name')
        repos = package.get('repos') or []
        patch_aliases = package.get('patch_aliases') or []
        override_arch = package.get('override_arch') or conf["architecture"]

        for alias in patch_aliases:
            if not alias:
                continue
            aliase_name = alias.get('name')
            aliases = alias.get('aliases') or []
            for al in aliases:
                if al:
                    aliase_map[al] = aliase_name

        for r in repos:
            repo = r['url']            
            match = re.findall(r"https://(.+?).com/(.+?)/(.+)", repo)
            
            if not match:
                logger.warning(f"[!] Invalid GitHub or GitLab URL: {repo}")
                continue
            
            repo_type = match[0][0]
            owner = match[0][1]
            repo_name = match[0][2]
            channel = 'pre-release' if r.get('pre-release') else 'latest'
            reps[repo] = channel
            
            repo_details.setdefault(repo, {
                'owner': owner,
                'repo_name': repo_name,
                'repo_type': repo_type,
                'channels': {}
            })

            channel_key = 'pre-release' if r.get('pre-release') else 'latest'
            repo_details[repo]['channels'][channel_key] = True

        entry = {
            'repos': reps,
            'patch_aliases': aliase_map,
            'override_arch': override_arch,
            'keep_version_name': bool(package.get('keep_version_name', False)),
            'display_name': str(package.get('display_name') or '').strip(),
            'stamp_parity': (str(package.get('stamp_parity') or '').strip().lower() or None),
        }
        if isinstance(package.get('mirror'), dict):
            entry['mirror'] = package['mirror']
        detailed_app_list.setdefault(package_name, {}).update(entry)

    return striplibs, detailed_app_list, repo_details, low_spec_mode, max_original_packages, max_patched_packages, global_arch

def make_download_list(target_package, detailed_app_list, package_version_req, target_ver, downloader) -> dict:
    arch = detailed_app_list[target_package]['override_arch']
    package_reqs = package_version_req.get(target_package, {})
    version_info = package_reqs.get(target_ver)
    
    if version_info is None:
        normalised_target_ver = downloader.normalise_version_name(target_ver)
        for version, details in package_reqs.items():
            if normalised_target_ver and downloader.normalise_version_name(version) == normalised_target_ver:
                version_info = details
                break

    ver_digits = re.findall(r"\d+", target_ver)
    tup_ver = tuple(int(d) for d in ver_digits) if ver_digits else (0, 0, 0)
    is_universal = version_info is None and "0.0.0" in package_reqs
    target_version_code = "No version codes supplied by patch"

    if version_info:
        if version_info.get('abi_version_codes'):
            target_version_code = version_info['abi_version_codes'].get(arch, "No version code for target arch")

    download_list = {
        target_package: {
            'target_versions': {
                (tup_ver, is_universal, target_ver): {
                    'version_str': target_ver,
                    'version_code': target_version_code
                }
            },
            'patch_attempt': 0,
            'arch': arch
        }
    }
    
    logger.info(f"\n[*] Pinned target version via upload/UI: {target_package} | {arch} | v{target_ver} | vc: {target_version_code}")

    return download_list

def check_patched_version(package_req: dict, patched: Path, sources: Path, force: bool, detailed_app_list: dict, morphe: Morphe):
    logger.debug(f"\npackage_req:\n{package_req}\n")
    needs_patching = {}

    for package_name, version_list in package_req.items():
        patched_package_path = patched / package_name
        arch = detailed_app_list[package_name]['override_arch']
        first_it = True
        target_versions = {}

        for version in version_list:

            if isinstance(version_list, dict):
                version_info = version_list[version]
                version_tup = version_info.get('tup_ver', (0, 0, 0)), False, str(version)
                target_vc = "No version codes supplied by patch"

                if version_info.get('abi_version_codes'):
                    target_vc = version_info['abi_version_codes'].get(arch, "No version code for target arch")
            else:
                version_digits = re.findall(r"\d+", str(version))
                version_tup = (tuple(int(d) for d in version_digits) if version_digits else (0, 0, 0)), False, str(version)
                target_vc = "No version codes supplied by patch"

            logger.info(f"\n[*] {package_name} | {arch} | v{version} | vc: {target_vc}")

            if not version:
                logger.warning(f" └── [!] Could not resolve version for {package_name}. Skipping...")
                continue

            if str(version).strip().lower() in ("0.0.0", "any", "latest", "any / latest"):
                if len(version_list) == 1:
                    logger.info(f" ├── [!] No version requirement for {package_name}. Looking for most up-to-date version for download...")

                elif not version_info.get('universal', True):
                    logger.info(f" ├── [!] An app specific patch for {package_name} has no version requirement. Looking for most up-to-date version for download...")
                
                else:
                    continue

                version_dict = apkpure_fetcher.get_latest_version(package_name, arch, sources)
                version = version_dict.get('version', None)

                if not version:
                    logger.warning(f" └── [!] Could not resolve latest version for {package_name}. Skipping...")
                    continue

                version_digits = re.findall(r"\d+", version)
                version_tup = (tuple(int(d) for d in version_digits) if version_digits else (0, 0, 0)), True, str(version)

            if force:
                logger.info(" └── Forced via automorph console. Added to needs patching list..")
                target_versions[version_tup] = {'version_str': version, 'version_code': target_vc}
                first_it = False
                continue

            patched_version_path = patched_package_path / version_slug(version)

            stamped_dirs = []
            if patched_package_path.is_dir():
                patterns = []
                for base in _stamped_bases(str(version)):
                    patterns.append(f"{base}.*")
                    patterns.append(f"{base}[0-9]*")
                for pattern in patterns:
                    stamped_dirs.extend(patched_package_path.glob(pattern))
                stamped_dirs = sorted({d for d in stamped_dirs if d != patched_version_path})

            if not patched_version_path.is_dir() and not stamped_dirs:
                logger.info(" └── Version directory does not exist. Added to needs patching list.")
                target_versions[version_tup] = {'version_str': version, 'version_code': target_vc}
                first_it = False
                continue
        
            logger.info(" ├── Version directory exists. Checking for apk...")

            filename = f"{package_name}_{version_slug(version)}_{arch}_patched.apk"
            file_path = patched_version_path / filename
            if file_path.is_file():
                
                if first_it:
                    if not morphe.check_repo_version(package_name, version):
                        logger.info(f" └── [✓] {filename} latest version {version} already patched. Skipping package...")
                        target_versions = {}
                        break

                    logger.info(f" └── [!] {filename} already exists, but patch repo version changed. Added to needs patching list.")
                    target_versions[version_tup] = {'version_str': version, 'version_code': target_vc, 'repatch': True}
                    first_it = False
                    continue

                logger.info(f" └── [✓] {filename} already exists - not proceeding with patch.")
                first_it = False
                continue

            if stamped_dirs:
                logger.info(f" └── [✓] Stamped build present ({stamped_dirs[-1].name}). Skipping package...")
                target_versions = {}
                break

            logger.info(f" └── {filename} does not exist. Added to needs patching list.")
            target_versions[version_tup] = {'version_str': version, 'version_code': target_vc}
            first_it = False

        if target_versions:
            sorted_target_versions = dict(sorted(target_versions.items(), key=lambda item: item[0], reverse=True))
            needs_patching[package_name] = {'target_versions': sorted_target_versions, 'patch_attempt': 0, 'arch': arch}

    logger.info("\n[*] SUMMARY: Packages in download list:")
    if needs_patching:
        for pkg, needs_patching_details in needs_patching.items():
            for i, ver_details in enumerate(needs_patching_details['target_versions'].values()):
                if i == 0:
                    logger.info(f" └── {pkg} | {needs_patching_details['arch']} | v{ver_details['version_str']} | vc: {ver_details['version_code']}")
                else:
                    logger.info(f"       └── Backup no. {i}: v{ver_details['version_str']} | vc: {ver_details['version_code']}")
    else:
        logger.info(" └── [✓] None! All packages are up to date.")

    return needs_patching

def _stamped_bases(version: str) -> list[str]:
    """Prefixes a stamped version can start with for an upstream version.

    Mirrors Morphe.stamped_version: the patch count is appended as a fourth
    component (<version>.<count>) or the last component counts down by one and
    the count is appended (<major>.<minor>.<last-1><count>). When the last
    component is zero the stamp borrows instead of clamping to zero
    (1.0.0 -> 0.9.9.<count>, 1.2.0 -> 1.1.9.<count>), so that prefix has to be
    searched too, otherwise a stamped build is never recognised and the package
    is rebuilt on every scheduled run.
    """
    numeric = re.match(r"\d+(?:\.\d+)*", str(version or "").strip())
    if not numeric:
        return []
    parts = numeric.group(0).split(".")
    bases = [numeric.group(0)]
    if len(parts) == 3:
        major, minor, patch = (int(p) for p in parts)
        if patch > 0:
            bases.append(f"{parts[0]}.{parts[1]}.{patch - 1}")
        elif minor > 0:
            bases.append(f"{major}.{minor - 1}.9")
        elif major > 0:
            bases.append(f"{major - 1}.9.9")
        else:
            bases.append("0.0.9")
    elif len(parts) == 2 and parts[-1].isdigit():
        bases.append(f"{parts[0]}.{max(int(parts[-1]) - 1, 0)}")
    elif len(parts) > 3 and parts[-1].isdigit():
        bases.append(".".join(parts[:-1] + [str(max(int(parts[-1]) - 1, 0))]))
    return bases


def _stamped_patterns(package_name: str, version: str, arch: str) -> list[str]:
    """Glob patterns for builds whose versionName was stamped after patching.

    Covers both schemes that exist in the field: the patch count appended as a fourth
    component (<version>.<count>) and the current one, which counts the last component
    down by one and appends the count (<major>.<minor>.<last-1><count>), including the
    borrowed form for versions that end in zero.
    """
    patterns = []
    for base in _stamped_bases(version):
        patterns.append(f"{package_name}_{base}.*_{arch}_patched.apk")
        patterns.append(f"{package_name}_{base}[0-9]*_{arch}_patched.apk")
    return patterns


def patch_piepline(package_name: str, details: dict, downloader: Downloader, morphe: Morphe, enabled_patches: dict, patched_dir: Path, striplibs: bool, force: bool, local_only: bool) -> tuple[bool, list[dict], dict]:
    targets = details['target_versions']
    patch_attempt = details.get('patch_attempt', 0)
    arch = details['arch']
    attempt_details = []
    failed_downloads = set()

    while patch_attempt < (len(targets) * 2):
        if patch_attempt < len(targets):
            run = 1
            target, target_details = list(targets.items())[patch_attempt]
            latest = target[1]
            target_version = target_details['version_str']
            target_vc = target_details['version_code']
            patched_package = patched_dir / package_name / version_slug(target_version) / f"{package_name}_{version_slug(target_version)}_{arch}_patched.apk"
        else:
            run = 2
            target, target_details = list(targets.items())[(patch_attempt - len(targets))]
            latest = target[1]
            target_version = target_details['version_str']
            target_vc = target_details['version_code']
            patched_package = patched_dir / package_name / version_slug(target_version) / f"{package_name}_{version_slug(target_version)}_{arch}_patched.apk"

            if len(failed_downloads) == len(targets):
                break
            if target_version in failed_downloads:
                patch_attempt += 1
                continue

        stamped = []
        if patched_package.parent.is_dir():
            for pattern in _stamped_patterns(package_name, target_version, arch):
                stamped.extend(patched_package.parent.glob(pattern))
            stamped = sorted({f for f in stamped if f != patched_package})

        if (patched_package.is_file() or stamped) and not force and not target_details.get('repatch'):
            logger.info(f" └── [✓] {package_name} {arch} v{target_version} is already patched.")
            return True, attempt_details, {'arch': arch, 'repos': None, "strat": run, 'output_dest': (stamped[-1] if stamped else patched_package), 'attempt': None}

        try:
            patch_list, dl_reason, package = downloader.download_package_main(package_name, target_version, target_vc, arch, local_only)

        except Exception as e:
            logger.exception(f" └── [!] Unexpected error downloading v{target_version}: {e}")
            patch_list, dl_reason, package = None, f"Unexpected download error: {e}", None

        if not patch_list:
            logger.warning(f" └── [!] Base APK download/verification failed for v{target_version}.")
            failed_downloads.add(target_version)

            attempt_details.append(
                {
                    "version": target_version, 
                    "run": run, 
                    "stage": "Download / Verification", 
                    "reason": dl_reason or f"Base APK download/verification failed for v{target_version}"
                }
            )

            patch_attempt += 1
            continue

        try:
            repos, options_to_use = morphe.check_options_to_use(package_name, target_version, latest, enabled_patches, run)

        except ValueError as e:
            logger.error(f" └── [!] Options resolution failed ({e}). Trying backup version...")
            attempt_details.append({'version': target_version, 'run': run, 'stage': "Options Resolution", 'reason': f"Options resolution failed ({e})"})
            patch_attempt += 1
            continue

        original_dir = patch_list.get('original_dir')
        result, dest, patch_reason, time = morphe.patch(package_name, target_version, repos, options_to_use, striplibs, run, arch, patched_package, original_dir)
        
        if result:
            winning_attempt = (patch_attempt + 1) if run == 1 else (patch_attempt - len(targets) + 1)

            patched = {
                'version_name': target_version, 
                'arch': arch,
                'repos': repos, 
                'strat': run, 
                'attempt': winning_attempt, 
                'options': options_to_use, 
                'output_dest': dest, 
                'results_dest': patch_reason, 
                'package': package, 
                'time': time
            }
            
            return True, attempt_details, patched

        attempt_details.append(
            {
            'version': target_version, 
            'run': run, 
            'stage': "Morphe Patching", 
            'reason': patch_reason or ("Incompatible bytecode" if run == 1 else "Fallback patch failure")
            }
        )
            
        if run == 1:
            if dest == "one_repo" and len(targets) == 1:
                logger.warning(f"\n[✗] Only attempt failed for {package_name} when attempting all enabled patches. No other versions to try.")
                return False, attempt_details, {'arch': arch, 'repos': None, "strat": None, 'output_dest': None, 'attempt': None}
            
            if patch_attempt < len(targets) - 1:
                logger.info(f" └── [!] Patch failed on v{target_version} with all enabled patches attempted. Falling back to next version...")
            else:
                logger.info(f" └── [!] Patch failed on v{target_version} with all enabled patches attempted. No more versions to try.")
                logger.info(f"      └── Will attempt to patch {list(targets.values())[0]['version_str']} with only version compatible patches enabled...")

        else:
            if patch_attempt < (len(targets) * 2) - 1:
                logger.info(f" └── [!] Patch failed on v{target_version} with version specific patches selected. Falling back to next version...")
 
        patch_attempt += 1

    logger.warning(f"\n[✗] All attempts failed for {package_name} when attempting to patch.")
    return False, attempt_details, {'arch': arch, 'repos': None, "strat": None, 'output_dest': None, 'attempt': None}

if __name__ == "__main__":
    project_root = Path(os.getenv("AUTOMORPH_ROOT", Path(__file__).resolve().parent.parent))
    config_file = project_root / "tools" / "automorph-data" / "config.yaml"

    if not config_file.is_file():
        raise FileNotFoundError(f"config.yaml not found at: {config_file}")

    if migrate_config_and_options:
        migrate_config_and_options(config_file, project_root / "tools" / "automorph-data" / "options")
    
    with config_file.open("r", encoding="utf-8") as f:
      conf = yaml.safe_load(f) or {}

    max_logs = conf.get("max_logs")

    logger, log_dir = logger_init(project_root)

    try:
        logger.info("Starting pipeline...")
        main(project_root, conf)
    except Exception as e:
        logger.exception("Pipeline crashed with an unhandled error: %s", e)
        raise
    finally:
        if max_logs:
            manager.clear_logs(log_dir, max_logs)
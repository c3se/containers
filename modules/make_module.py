#!/usr/bin/env python3

import json
import logging
import re
import subprocess
from argparse import ArgumentParser
from difflib import unified_diff
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)


parser = ArgumentParser(description="Create module files for already built containers.")
parser.add_argument("paths", type=Path, nargs="+", help="Path(s) to existing .sif files")
parser.add_argument("--only-cache", action="store_true")
parser.add_argument("--force", "-f", action="store_true")
parser.add_argument("--skip-on-error", action="store_true")
parser.add_argument("--log-level", default="WARNING", choices=["NOTSET", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
parser.add_argument("--dry-run", "-D", action="store_true")


def parse_metadata(sif: Path) -> dict[str, Any]:
    """Parse metadata for sif file"""
    # First check for related .metadata.json file
    metadata = {}
    metadata_file = sif.parent / ".metadata.json"
    if metadata_file.is_file():
        metadata = json.loads(metadata_file.read_text())
    if "version" in metadata:
        raise RuntimeError(f"Default value for version found, this is not valid. File {metadata_file}.")

    # If specific entry exists for filename use that
    specific_metadata = metadata.get(sif.name, {})
    for key in list(metadata.keys()):
        # Then remove all specific entries
        if key.endswith(".sif"):
            del metadata[key]
    metadata.update(specific_metadata)

    # Abort parsing early if create_module is False
    if not metadata.get("create_module", True):
        return metadata

    # Parse filename for name and version
    namepattern = re.escape(metadata["name"]) if "name" in metadata else "[^-]+"
    versionpattern = metadata.get("versionpattern", ".+")
    pattern = fr"(?P<name>{namepattern})-(?P<version>{versionpattern})\.sif"
    m = re.fullmatch(pattern, sif.name, flags=re.IGNORECASE)
    if not m:
        raise RuntimeError(f"Failed to parse name and version from {sif.name}")

    parsed_name = m.group("name")
    if "name" not in metadata and parsed_name != sif.parent.name:
        raise RuntimeError(f'Mismatch between parsed name "{parsed_name}" and parent directory "{sif.parent.name}".')

    parsed_version = m.group("version")
    if (
        "version" not in metadata
        and "versionpattern" not in metadata
        and not parsed_version[:1].isdigit()
    ):
        raise RuntimeError(f'Unexpected version format "{parsed_version}" from {sif.name}.')

    # .metadata.json preceeds parsing rules
    name = metadata.get("name", parsed_name)

    # Add defaults
    # these are also all the implemented and expected values
    defaults = {
        "name": parsed_name,
        "version": parsed_version,
        "container_image": sif,
        "exec_aliases": [],
        "help": f"""

Description
===========
{name} container.
""",
        "whatis": f"Description: {name}",
        "create_module": True,
    }
    for k, v in defaults.items():
        # Add values, but don't overwrite
        if k not in metadata:
            metadata[k] = v

    # Check for unexpected keys
    for key in metadata:
        if key not in defaults:
            raise RuntimeError(f"Unexpected metadata key {key}")
    return metadata


def get_lua_content(metadata: dict) -> str:
    '''Creates contents of lmod module file from metadata'''
    custom_set_aliases = "".join([
        f'set_alias("{alias}", "apptainer exec " .. container_image .. " {alias}")\n'
        for alias in metadata["exec_aliases"]
    ])
    custom_aliases_names = "".join(f"{alias}, " for alias in metadata["exec_aliases"])
    try:
        return f"""help([==[{metadata["help"]}]==])

whatis([==[{metadata["whatis"]}]==])

local root = "{metadata["container_image"].parent}"
local name = "{metadata["name"]}"
local version = "{metadata["version"]}"

conflict(name)

local container_image = pathJoin(root, "{metadata["container_image"].name}")
setenv("CONTAINER_IMAGE", container_image)
set_alias(name .. "_exec", "apptainer exec " .. container_image)
set_alias(name .. "_shell", "apptainer shell " .. container_image)
{custom_set_aliases}
LmodMessage('Use "apptainer cmd $CONTAINER_IMAGE ..." or the {custom_aliases_names}"' .. name .. '_exec" and "' .. name .. '_shell" helper aliases')
""".format(**metadata)
    except KeyError:
        logger.error(f"Couldn't create module file content from {metadata}")
        raise


def create_module(
    sif: Path,
    tree: Path,
    force: bool = False,
    dry_run: bool = False,
):
    """Create a lmod module file for sif file."""
    # Parse metadata
    sif = Path(sif).resolve()
    metadata = parse_metadata(sif)
    if not metadata["create_module"]:
        logger.info(f"Skipping {sif.name} based on metadata.")
        return
    name = metadata["name"]
    version = metadata["version"]

    # Create content of lua file
    lua_content = get_lua_content(metadata)

    logger.info(f'Creating module "container/{name}/{version}" from\n  {sif}.')

    out = tree / "container" / name / f"{version}.lua"
    
    # Handle possibly already existing module file
    if out.is_file():
        existing = out.read_text()

        if lua_content == existing:
            # Skip if no changes
            logger.debug(f"Skipped {out} (identical file exists).")
            return

        elif not force:
            # Ask if overwrite or not
            prompt = "Module file exists. Overwrite? [Y/N] "
            print(
                '\n'.join(
                    unified_diff(
                        a=existing.splitlines(),
                        b=lua_content.splitlines(),
                        fromfile=str(out),
                        tofile="new file",
                    )
                )
            )
            while (answer := input(prompt).strip().lower()) not in {"y", "n"}:
                print("Please enter Y or N.")
            if answer == "n":
                return
        else:
            logger.warning(f"Writing over existing {out}.")
                
    # Write template to file
    if not dry_run:
        logger.info("Creating module file...")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(lua_content)
    else:
        print(f"DRYRUN: Creating directory: {out.parent}")
        print(f"DRYRUN: Writing file: {out}")
        print(lua_content)
    logger.info(f"Created {out}")


def update_spider_cache(tree: Path):
    logger.info(f'Regenerating spider cache for {tree}')
    subprocess.run(
        [
            'flock', '-n', f'{tree}/.spider.lock', 
            '/usr/share/lmod/lmod/libexec/update_lmod_system_cache_files',
            '-d', f'{tree}/../cacheDir', 
            '-t', f'{tree}/../cacheTS.txt',
            f'{tree}/',
        ],
        check=True,
    )


def main():
    args = parser.parse_args()
    tree = Path("/apps/containers/modules/")
    logging.basicConfig(level=args.log_level)

    if not args.only_cache:
        for path in args.paths:
            try:
                create_module(path, tree=tree, force=args.force, dry_run=args.dry_run)
            except RuntimeError as e:
                logger.error(f"Failed to create module for {path}")
                if args.skip_on_error:
                    logger.error(e)
                    continue
                raise

    if not args.dry_run:
        update_spider_cache(tree=tree)
    else:
        print(f"DRYRUN: Create spider cache under {tree}")


if __name__ == "__main__":
    main()

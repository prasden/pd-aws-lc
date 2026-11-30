#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0 OR ISC

set -exu

source tests/ci/common_posix_setup.sh

# Optional librelp git ref (tag or branch), defaults to librelp's "master" branch.
LIBRELP_REF="${1:-}"

# Set up environment.

# SYS_ROOT
#  - SRC_ROOT(aws-lc)
#  - SCRATCH_FOLDER
#    - librelp
#    - AWS_LC_BUILD_FOLDER
#    - AWS_LC_INSTALL_FOLDER
#    - LIBRELP_BUILD_FOLDER

# Assumes script is executed from the root of aws-lc directory
SCRATCH_FOLDER="${SYS_ROOT}/LIBRELP_BUILD_ROOT"
LIBRELP_SRC_FOLDER="${SCRATCH_FOLDER}/librelp"
LIBRELP_BUILD_FOLDER="${SCRATCH_FOLDER}/librelp-aws-lc"
LIBRELP_PATCH_ROOT="${SRC_ROOT}/tests/ci/integration/librelp_patch"
AWS_LC_BUILD_FOLDER="${SCRATCH_FOLDER}/aws-lc-build"
AWS_LC_INSTALL_FOLDER="${SCRATCH_FOLDER}/aws-lc-install"

function librelp_build() {
  autoreconf -fi  
  PKG_CONFIG_PATH="${AWS_LC_INSTALL_FOLDER}/lib/pkgconfig" ./configure --enable-tls-openssl --enable-compile-warnings=yes
  make -j ${NUM_CPU_THREADS}
}

function librelp_run_tests() {
  export LD_LIBRARY_PATH="${AWS_LC_INSTALL_FOLDER}/lib"
  make -j "$NUM_CPU_THREADS" check
}

# TODO: Remove this when we make an upstream contribution.
function librelp_patch_build() {
  for patchfile in $(find -L "${LIBRELP_PATCH_BUILD_FOLDER}" -type f -name '*.patch'); do
    echo "Apply patch $patchfile..."
    patch -p1 --quiet -i "$patchfile"
  done
}

# Map librelp git ref to its patch subdirectory. Each supported ref needs its
# own subdir under librelp_patch/ because patches drift as librelp evolves.
function librelp_patch_folder_for_ref() {
  case "$1" in
    ""|main|master)
      echo "${LIBRELP_PATCH_ROOT}/main" ;;
    v1.13)
      echo "${LIBRELP_PATCH_ROOT}/v1.13" ;;
    *)
      echo "ERROR: no patch directory configured for librelp ref '$1'" >&2
      echo "Add one under ${LIBRELP_PATCH_ROOT}/ and update librelp_patch_folder_for_ref." >&2
      return 1 ;;
  esac
}

LIBRELP_PATCH_BUILD_FOLDER="$(librelp_patch_folder_for_ref "${LIBRELP_REF}")" || exit 1

mkdir -p ${SCRATCH_FOLDER}
rm -rf ${SCRATCH_FOLDER}/*
cd ${SCRATCH_FOLDER}

# Clone the given ref (e.g. a release tag), or librelp's "master" branch when unset.
if [[ -n "${LIBRELP_REF}" ]]; then
  git clone --depth 1 --branch "${LIBRELP_REF}" https://github.com/rsyslog/librelp.git ${LIBRELP_SRC_FOLDER}
else
  git clone --depth 1 https://github.com/rsyslog/librelp.git ${LIBRELP_SRC_FOLDER}
fi
record_repo_commit "${LIBRELP_SRC_FOLDER}"
mkdir -p ${AWS_LC_BUILD_FOLDER} ${AWS_LC_INSTALL_FOLDER} ${LIBRELP_BUILD_FOLDER}
ls

aws_lc_build "$SRC_ROOT" "$AWS_LC_BUILD_FOLDER" "$AWS_LC_INSTALL_FOLDER" -DBUILD_TESTING=OFF -DBUILD_TOOL=OFF -DCMAKE_BUILD_TYPE=RelWithDebInfo -DBUILD_SHARED_LIBS=1

# Build librelp from source.
pushd ${LIBRELP_SRC_FOLDER}

librelp_patch_build
librelp_build
librelp_run_tests

popd

${AWS_LC_BUILD_FOLDER}/check-linkage.sh "${LIBRELP_SRC_FOLDER}/src/.libs/librelp.so" crypto || exit 1
${AWS_LC_BUILD_FOLDER}/check-linkage.sh "${LIBRELP_SRC_FOLDER}/src/.libs/librelp.so" ssl || exit 1

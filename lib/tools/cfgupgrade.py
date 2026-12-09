#
#

# Copyright (C) 2007, 2008, 2009, 2010, 2011, 2012, 2013, 2014, 2015 Google Inc.
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met:
#
# 1. Redistributions of source code must retain the above copyright notice,
# this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright
# notice, this list of conditions and the following disclaimer in the
# documentation and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS
# IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED
# TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR
# PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR
# CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL,
# EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
# PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR
# PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF
# LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING
# NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
# SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

"""Library of the tools/cfgupgrade utility.

This code handles only the types supported by simplejson. As an
example, 'set' is a 'list'.

"""

import copy
import os
import os.path
import sys
import logging
import optparse
import time
import functools
from io import StringIO

from ganeti import cli
from ganeti import constants
from ganeti import serializer
from ganeti import utils
from ganeti import bootstrap
from ganeti import config
from ganeti import pathutils
from ganeti import netutils

from ganeti.utils import version


#: Target major version we will upgrade to
TARGET_MAJOR = constants.CONFIG_MAJOR
#: Target minor version we will upgrade to
TARGET_MINOR = constants.CONFIG_MINOR
#: Last supported v2.x minor
LAST_V2_MINOR = 16
#: Last supported v3.x minor
LAST_V3_MINOR = 1

# Downgrade targets the previous stable version. Within a major series that is
# the preceding minor; the first release of a new major series (x.0) instead
# downgrades to the last minor of the preceding series.
if TARGET_MINOR > 0:
  #: Target major version for downgrade
  DOWNGRADE_MAJOR = TARGET_MAJOR
  #: Target minor version for downgrade
  DOWNGRADE_MINOR = TARGET_MINOR - 1
else:
  #: Target major version for downgrade
  DOWNGRADE_MAJOR = TARGET_MAJOR - 1
  #: Target minor version for downgrade
  DOWNGRADE_MINOR = LAST_V3_MINOR

# map of legacy device types
# (mapping differing old LD_* constants to new DT_* constants)
DEV_TYPE_OLD_NEW = {"lvm": constants.DT_PLAIN, "drbd8": constants.DT_DRBD8}
# (mapping differing new DT_* constants to old LD_* constants)
DEV_TYPE_NEW_OLD = dict((v, k) for k, v in DEV_TYPE_OLD_NEW.items())


class Error(Exception):
  """Generic exception"""
  pass


def ParseOptions(args=None):
  parser = optparse.OptionParser(usage="%prog [--debug|--verbose] [--force]")
  parser.add_option("--dry-run", dest="dry_run",
                    action="store_true",
                    help="Try to do the conversion, but don't write"
                         " output file")
  parser.add_option(cli.FORCE_OPT)
  parser.add_option(cli.DEBUG_OPT)
  parser.add_option(cli.VERBOSE_OPT)
  parser.add_option("--ignore-hostname", dest="ignore_hostname",
                    action="store_true", default=False,
                    help="Don't abort if hostname doesn't match")
  parser.add_option("--path", help="Convert configuration in this"
                    " directory instead of '%s'" % pathutils.DATA_DIR,
                    default=pathutils.DATA_DIR, dest="data_dir")
  parser.add_option("--confdir",
                    help=("Use this directory instead of '%s'" %
                          pathutils.CONF_DIR),
                    default=pathutils.CONF_DIR, dest="conf_dir")
  parser.add_option("--no-verify",
                    help="Do not verify configuration after upgrade",
                    action="store_true", dest="no_verify", default=False)
  parser.add_option("--downgrade",
                    help="Downgrade to the previous stable version",
                    action="store_true", dest="downgrade", default=False)
  return parser.parse_args(args=args)


def OrFail(description=None):
  """Make failure non-fatal and improve reporting."""
  def wrapper(f):
    @functools.wraps(f)
    def wrapped(self):
      safety = copy.deepcopy(self.config_data)
      try:
        f(self)
      except BaseException as e:
        msg = "%s failed:\n%s" % (description or f.func_name, e)
        logging.exception(msg)
        self.config_data = safety
        self.errors.append(msg)
    return wrapped
  return wrapper


class CfgUpgrade(object):
  def __init__(self, opts, args):
    self.opts = opts
    self.args = args
    self.errors = []

  def Run(self):
    """Main program.

    """
    self._ComposePaths()

    self.SetupLogging()

    # Option checking
    if self.args:
      raise Error("No arguments expected")
    if self.opts.downgrade and not self.opts.no_verify:
      self.opts.no_verify = True

    # Check master name
    if not (self.CheckHostname(self.opts.SSCONF_MASTER_NODE) or
            self.opts.ignore_hostname):
      logging.error("Aborting due to hostname mismatch")
      sys.exit(constants.EXIT_FAILURE)

    self._AskUser()

    # Check whether it's a Ganeti configuration directory
    if not (os.path.isfile(self.opts.CONFIG_DATA_PATH) and
            os.path.isfile(self.opts.SERVER_PEM_PATH) and
            os.path.isfile(self.opts.KNOWN_HOSTS_PATH)):
      raise Error(("%s does not seem to be a Ganeti configuration"
                   " directory") % self.opts.data_dir)

    if not os.path.isdir(self.opts.conf_dir):
      raise Error("Not a directory: %s" % self.opts.conf_dir)

    self.config_data = serializer.LoadJson(utils.ReadFile(
        self.opts.CONFIG_DATA_PATH))

    try:
      config_version = self.config_data["version"]
    except KeyError:
      raise Error("Unable to determine configuration version")

    (config_major, config_minor, config_revision) = \
      version.SplitVersion(config_version)

    logging.info("Found configuration version %s (%d.%d.%d)",
                 config_version, config_major, config_minor, config_revision)

    if "config_version" in self.config_data["cluster"]:
      raise Error("Inconsistent configuration: found config_version in"
                  " configuration file")

    # Downgrade to the previous stable version
    if self.opts.downgrade:
      self._Downgrade(config_major, config_minor, config_version,
                      config_revision)

    # Upgrade from 2.0-2.16 and 3.0-3.1 to the target version
    elif ((config_major == TARGET_MAJOR and config_minor in range(TARGET_MINOR))
         or (config_major == 3 and config_minor in range(LAST_V3_MINOR + 1))
         or (config_major == 2 and config_minor in range(LAST_V2_MINOR + 1))):
      if config_revision != 0:
        logging.warning("Config revision is %s, not 0", config_revision)
      if not self.UpgradeAll():
        raise Error("Upgrade failed:\n%s" % '\n'.join(self.errors))

    elif config_major == TARGET_MAJOR and config_minor == TARGET_MINOR:
      logging.info("No changes necessary")

    else:
      raise Error("Configuration version %d.%d.%d not supported by this tool" %
                  (config_major, config_minor, config_revision))

    try:
      logging.info("Writing configuration file to %s",
                   self.opts.CONFIG_DATA_PATH)
      utils.WriteFile(file_name=self.opts.CONFIG_DATA_PATH,
                      data=serializer.DumpJson(self.config_data),
                      mode=0o600,
                      dry_run=self.opts.dry_run,
                      backup=True)

      if not self.opts.dry_run:
        # This creates the cluster certificate if it does not exist yet.
        # In this case, we do not automatically create a client certificate
        # as well, because if the cluster certificate did not exist before,
        # no client certificate will exist on any node yet. In this case
        # all client certificate should be renewed by 'gnt-cluster
        # renew-crypto --new-node-certificates'. This will be enforced
        # by a nagging warning in 'gnt-cluster verify'.
        bootstrap.GenerateClusterCrypto(
          False, False, False, False, False, False, None,
          nodecert_file=self.opts.SERVER_PEM_PATH,
          rapicert_file=self.opts.RAPI_CERT_FILE,
          spicecert_file=self.opts.SPICE_CERT_FILE,
          spicecacert_file=self.opts.SPICE_CACERT_FILE,
          hmackey_file=self.opts.CONFD_HMAC_KEY,
          cds_file=self.opts.CDS_FILE)

    except Exception:
      logging.critical("Writing configuration failed. It is probably in an"
                       " inconsistent state and needs manual intervention.")
      raise

    self._TestLoadingConfigFile()

  def SetupLogging(self):
    """Configures the logging module.

    """
    formatter = logging.Formatter("%(asctime)s: %(message)s")

    stderr_handler = logging.StreamHandler()
    stderr_handler.setFormatter(formatter)
    if self.opts.debug:
      stderr_handler.setLevel(logging.NOTSET)
    elif self.opts.verbose:
      stderr_handler.setLevel(logging.INFO)
    else:
      stderr_handler.setLevel(logging.WARNING)

    root_logger = logging.getLogger("")
    root_logger.setLevel(logging.NOTSET)
    root_logger.addHandler(stderr_handler)

  @staticmethod
  def CheckHostname(path):
    """Ensures hostname matches ssconf value.

    @param path: Path to ssconf file

    """
    ssconf_master_node = utils.ReadOneLineFile(path)
    hostname = netutils.GetHostname().name

    if ssconf_master_node == hostname:
      return True

    logging.warning("Warning: ssconf says master node is '%s', but this"
                    " machine's name is '%s'; this tool must be run on"
                    " the master node", ssconf_master_node, hostname)
    return False

  @staticmethod
  def _FillIPolicySpecs(default_ipolicy, ipolicy):
    if "minmax" in ipolicy:
      for (key, spec) in ipolicy["minmax"][0].items():
        for (par, val) in default_ipolicy["minmax"][0][key].items():
          if par not in spec:
            spec[par] = val

  def UpgradeIPolicy(self, ipolicy, default_ipolicy, isgroup):
    minmax_keys = ["min", "max"]
    if any((k in ipolicy) for k in minmax_keys):
      minmax = {}
      for key in minmax_keys:
        if key in ipolicy:
          if ipolicy[key]:
            minmax[key] = ipolicy[key]
          del ipolicy[key]
      if minmax:
        ipolicy["minmax"] = [minmax]
    if isgroup and "std" in ipolicy:
      del ipolicy["std"]
    self._FillIPolicySpecs(default_ipolicy, ipolicy)

  @OrFail("Setting networks")
  def UpgradeNetworks(self):
    assert isinstance(self.config_data, dict)
    # pylint can't infer config_data type
    # pylint: disable=E1103
    networks = self.config_data.get("networks", None)
    if not networks:
      self.config_data["networks"] = {}

  @OrFail("Upgrading cluster")
  def UpgradeCluster(self):
    assert isinstance(self.config_data, dict)
    # pylint can't infer config_data type
    # pylint: disable=E1103
    cluster = self.config_data.get("cluster", None)
    if cluster is None:
      raise Error("Cannot find cluster")

    ipolicy = cluster.setdefault("ipolicy", None)
    if ipolicy:
      self.UpgradeIPolicy(ipolicy, constants.IPOLICY_DEFAULTS, False)
    ial_params = cluster.get("default_iallocator_params", None)

    if not ial_params:
      cluster["default_iallocator_params"] = {}

    if not "candidate_certs" in cluster:
      cluster["candidate_certs"] = {}

    cluster["instance_communication_network"] = \
      cluster.get("instance_communication_network", "")

    for nicparams in cluster.get("nicparams", {}).values():
      self._UpgradeNicVlan(nicparams)

    cluster["install_image"] = \
      cluster.get("install_image", "")

    cluster["zeroing_image"] = \
      cluster.get("zeroing_image", "")

    cluster["compression_tools"] = \
      cluster.get("compression_tools", constants.IEC_DEFAULT_TOOLS)

    if "enabled_user_shutdown" not in cluster:
      cluster["enabled_user_shutdown"] = False

    cluster["data_collectors"] = cluster.get("data_collectors", {})
    for name in constants.DATA_COLLECTOR_NAMES:
      cluster["data_collectors"][name] = \
        cluster["data_collectors"].get(
            name, dict(active=True,
                       interval=constants.MOND_TIME_INTERVAL * 1e6))

    # These parameters are set to pre-2.16 default values, which
    # differ from post-2.16 default values
    if "ssh_key_type" not in cluster:
      cluster["ssh_key_type"] = constants.SSHK_DSA

    if "ssh_key_bits" not in cluster:
      cluster["ssh_key_bits"] = 1024

    if "hvparams" in cluster:
      variants = [constants.HT_XEN_PVM, constants.HT_XEN_HVM]
      for variant in variants:
        if variant in cluster["hvparams"]:
          cluster["hvparams"][variant].pop("xen_cmd", None)

      # HT_DISCARD_DEFAULT removed with 3.1.0
      if constants.HV_DISK_DISCARD in cluster["hvparams"][constants.HT_KVM] \
         and cluster["hvparams"][constants.HT_KVM][constants.HV_DISK_DISCARD] \
              == "default":
        cluster["hvparams"][constants.HT_KVM][constants.HV_DISK_DISCARD] = \
          constants.HT_DISCARD_IGNORE

      # boot_type added with 4.0: synthesize it for the KVM cluster defaults
      # from the literal state of kernel_path (non-empty -> direct kernel boot,
      # empty/absent -> BIOS boot), preserving pre-4.0 behaviour. Idempotent so
      # repeated UpgradeAll runs are safe.
      # Pre-4.0 had no OVMF support, so this synthesis can only ever yield
      # direct_kernel or bios - never uefi/direct_kernel_uefi.
      kvm_hvparams = cluster["hvparams"].get(constants.HT_KVM)
      if kvm_hvparams is not None and \
         constants.HV_BOOT_TYPE not in kvm_hvparams:
        if kvm_hvparams.get(constants.HV_KERNEL_PATH):
          kvm_hvparams[constants.HV_BOOT_TYPE] = constants.HT_BOOT_DIRECT_KERNEL
        else:
          kvm_hvparams[constants.HV_BOOT_TYPE] = constants.HT_BOOT_BIOS

  def _UpgradeNicVlan(self, nicparams):
    """Normalize a stored VLAN to the canonical form.

    Bare VLANs (e.g. "174" or "174:200") could be stored historically
    because instance modify, RAPI, and network connect never validated
    them; rewrite them to the strict format (".174", ".174:200").
    """
    vlan = nicparams.get(constants.NIC_VLAN, "")
    if vlan and vlan[0].isdigit():
      nicparams[constants.NIC_VLAN] = "." + vlan

  @OrFail("Upgrading groups")
  def UpgradeGroups(self):
    cl_ipolicy = self.config_data["cluster"].get("ipolicy")
    for group in self.config_data["nodegroups"].values():
      networks = group.get("networks", None)
      if not networks:
        group["networks"] = {}
      for netparams in group["networks"].values():
        self._UpgradeNicVlan(netparams)
      ipolicy = group.get("ipolicy", None)
      if ipolicy:
        if cl_ipolicy is None:
          raise Error("A group defines an instance policy but there is no"
                      " instance policy at cluster level")
        self.UpgradeIPolicy(ipolicy, cl_ipolicy, True)

  def GetExclusiveStorageValue(self):
    """Return a conservative value of the exclusive_storage flag.

    Return C{True} if the cluster or at least a nodegroup have the flag set.

    """
    ret = False
    cluster = self.config_data["cluster"]
    ndparams = cluster.get("ndparams")
    if ndparams is not None and ndparams.get("exclusive_storage"):
      ret = True
    for group in self.config_data["nodegroups"].values():
      ndparams = group.get("ndparams")
      if ndparams is not None and ndparams.get("exclusive_storage"):
        ret = True
    return ret

  def RemovePhysicalId(self, disk):
    if "children" in disk:
      for d in disk["children"]:
        self.RemovePhysicalId(d)
    if "physical_id" in disk:
      del disk["physical_id"]

  def ChangeDiskDevType(self, disk, dev_type_map):
    """Replaces disk's dev_type attributes according to the given map.

    This can be used for both, up or downgrading the disks.
    """
    if disk["dev_type"] in dev_type_map:
      disk["dev_type"] = dev_type_map[disk["dev_type"]]
    if "children" in disk:
      for child in disk["children"]:
        self.ChangeDiskDevType(child, dev_type_map)

  def UpgradeDiskDevType(self, disk):
    """Upgrades the disks' device type."""
    self.ChangeDiskDevType(disk, DEV_TYPE_OLD_NEW)

  @staticmethod
  def _ConvertNicNameToUuid(iobj, network2uuid):
    for nic in iobj["nics"]:
      name = nic.get("network", None)
      if name:
        uuid = network2uuid.get(name, None)
        if uuid:
          print("NIC with network name %s found."
                " Substituting with uuid %s." % (name, uuid))
          nic["network"] = uuid

  @classmethod
  def AssignUuid(cls, disk):
    if not "uuid" in disk:
      disk["uuid"] = utils.io.NewUUID()
    if "children" in disk:
      for d in disk["children"]:
        cls.AssignUuid(d)

  def _ConvertDiskAndCheckMissingSpindles(self, iobj, instance):
    missing_spindles = False
    if "disks" not in iobj:
      raise Error("Instance '%s' doesn't have a disks entry?!" % instance)
    disks = iobj["disks"]
    if not all(isinstance(d, str) for d in disks):
      #  Disks are not top level citizens
      for idx, dobj in enumerate(disks):
        self.RemovePhysicalId(dobj)

        expected = "disk/%s" % idx
        current = dobj.get("iv_name", "")
        if current != expected:
          logging.warning("Updating iv_name for instance %s/disk %s"
                          " from '%s' to '%s'",
                          instance, idx, current, expected)
          dobj["iv_name"] = expected

        if "dev_type" in dobj:
          self.UpgradeDiskDevType(dobj)

        if not "spindles" in dobj:
          missing_spindles = True

        self.AssignUuid(dobj)
    return missing_spindles

  @OrFail("Upgrading instance with spindles")
  def UpgradeInstances(self):
    """Upgrades the instances' configuration."""

    network2uuid = dict((n["name"], n["uuid"])
                        for n in self.config_data["networks"].values())
    if "instances" not in self.config_data:
      raise Error("Can't find the 'instances' key in the configuration!")

    missing_spindles = False
    for instance, iobj in self.config_data["instances"].items():
      self._ConvertNicNameToUuid(iobj, network2uuid)
      if self._ConvertDiskAndCheckMissingSpindles(iobj, instance):
        missing_spindles = True
      if "admin_state_source" not in iobj:
        iobj["admin_state_source"] = constants.ADMIN_SOURCE

      if "hvparams" in iobj and constants.HV_DISK_DISCARD in iobj["hvparams"]:
        if iobj["hvparams"][constants.HV_DISK_DISCARD] == "default":
          iobj["hvparams"][constants.HV_DISK_DISCARD] = \
            constants.HT_DISCARD_IGNORE
          logging.info("disk_discard was explicitly set to 'default' on "
                       "instance '%s': migrated to 'ignore'" % iobj["name"])

      # boot_type added with 4.0. Under the seed model every KVM instance owns
      # an explicit boot_type, so pin it here from the instance's *effective*
      # kernel_path (instance override if present, else the cluster KVM
      # default): non-empty -> direct_kernel, empty -> bios. This inverts the
      # pre-4.0-development "don't freeze inheritance" rule: there is no
      # cluster inheritance for boot_type anymore.
      # Pre-4.0 had no OVMF support, so this synthesis can only ever yield
      # direct_kernel or bios - never uefi/direct_kernel_uefi.
      kvm_hvparams = self.config_data["cluster"].get("hvparams", {}).get(
        constants.HT_KVM, {})
      ihvparams = iobj.get("hvparams")
      if ihvparams is not None and \
         iobj.get("hypervisor") == constants.HT_KVM and \
         constants.HV_BOOT_TYPE not in ihvparams:
        if ihvparams.get(constants.HV_KERNEL_PATH,
                         kvm_hvparams.get(constants.HV_KERNEL_PATH, "")):
          ihvparams[constants.HV_BOOT_TYPE] = constants.HT_BOOT_DIRECT_KERNEL
        else:
          ihvparams[constants.HV_BOOT_TYPE] = constants.HT_BOOT_BIOS

      for nic in iobj.get("nics", []):
        self._UpgradeNicVlan(nic.get("nicparams", {}))

    if self.GetExclusiveStorageValue() and missing_spindles:
      # We cannot be sure that the instances that are missing spindles have
      # exclusive storage enabled (the check would be more complicated), so we
      # give a noncommittal message
      logging.warning("Some instance disks could be needing to update the"
                      " spindles parameter; you can check by running"
                      " 'gnt-cluster verify', and fix any problem with"
                      " 'gnt-cluster repair-disk-sizes'")

  def UpgradeRapiUsers(self):
    if (os.path.isfile(self.opts.RAPI_USERS_FILE_PRE24) and
        not os.path.islink(self.opts.RAPI_USERS_FILE_PRE24)):
      if os.path.exists(self.opts.RAPI_USERS_FILE):
        raise Error("Found pre-2.4 RAPI users file at %s, but another file"
                    " already exists at %s" %
                    (self.opts.RAPI_USERS_FILE_PRE24,
                     self.opts.RAPI_USERS_FILE))
      logging.info("Found pre-2.4 RAPI users file at %s, renaming to %s",
                   self.opts.RAPI_USERS_FILE_PRE24, self.opts.RAPI_USERS_FILE)
      if not self.opts.dry_run:
        utils.RenameFile(self.opts.RAPI_USERS_FILE_PRE24,
                         self.opts.RAPI_USERS_FILE,
                         mkdir=True, mkdir_mode=0o750)

    # Create a symlink for RAPI users file
    if (not (os.path.islink(self.opts.RAPI_USERS_FILE_PRE24) or
             os.path.isfile(self.opts.RAPI_USERS_FILE_PRE24)) and
        os.path.isfile(self.opts.RAPI_USERS_FILE)):
      logging.info("Creating symlink from %s to %s",
                   self.opts.RAPI_USERS_FILE_PRE24, self.opts.RAPI_USERS_FILE)
      if not self.opts.dry_run:
        os.symlink(self.opts.RAPI_USERS_FILE, self.opts.RAPI_USERS_FILE_PRE24)

  def UpgradeWatcher(self):
    # Remove old watcher state file if it exists
    if os.path.exists(self.opts.WATCHER_STATEFILE):
      logging.info("Removing watcher state file %s",
                   self.opts.WATCHER_STATEFILE)
      if not self.opts.dry_run:
        utils.RemoveFile(self.opts.WATCHER_STATEFILE)

  @OrFail("Upgrading file storage paths")
  def UpgradeFileStoragePaths(self):
    # Write file storage paths
    if not os.path.exists(self.opts.FILE_STORAGE_PATHS_FILE):
      cluster = self.config_data["cluster"]
      file_storage_dir = cluster.get("file_storage_dir")
      shared_file_storage_dir = cluster.get("shared_file_storage_dir")
      del cluster

      logging.info("Ganeti 2.7 and later only allow whitelisted directories"
                   " for file storage; writing existing configuration values"
                   " into '%s'",
                   self.opts.FILE_STORAGE_PATHS_FILE)

      if file_storage_dir:
        logging.info("File storage directory: %s", file_storage_dir)
      if shared_file_storage_dir:
        logging.info("Shared file storage directory: %s",
                     shared_file_storage_dir)

      buf = StringIO()
      buf.write("# List automatically generated from configuration by\n")
      buf.write("# cfgupgrade at %s\n" % time.asctime())
      if file_storage_dir:
        buf.write("%s\n" % file_storage_dir)
      if shared_file_storage_dir:
        buf.write("%s\n" % shared_file_storage_dir)
      utils.WriteFile(file_name=self.opts.FILE_STORAGE_PATHS_FILE,
                      data=buf.getvalue(),
                      mode=0o600,
                      dry_run=self.opts.dry_run,
                      backup=True)

  @staticmethod
  def GetNewNodeIndex(nodes_by_old_key, old_key, new_key_field):
    if old_key not in nodes_by_old_key:
      logging.warning("Can't find node '%s' in configuration, "
                      "assuming that it's already up-to-date", old_key)
      return old_key
    return nodes_by_old_key[old_key][new_key_field]

  def ChangeNodeIndices(self, config_data, old_key_field, new_key_field):
    def ChangeDiskNodeIndices(disk):
      # Note: 'drbd8' is a legacy device type from pre 2.9 and needs to be
      # considered when up/downgrading from/to any versions touching 2.9 on the
      # way.
      drbd_disk_types = set(["drbd8"]) | constants.DTS_DRBD
      if disk["dev_type"] in drbd_disk_types:
        for i in range(0, 2):
          disk["logical_id"][i] = self.GetNewNodeIndex(nodes_by_old_key,
                                                       disk["logical_id"][i],
                                                       new_key_field)
      if "children" in disk:
        for child in disk["children"]:
          ChangeDiskNodeIndices(child)

    nodes_by_old_key = {}
    nodes_by_new_key = {}
    for (_, node) in config_data["nodes"].items():
      nodes_by_old_key[node[old_key_field]] = node
      nodes_by_new_key[node[new_key_field]] = node

    config_data["nodes"] = nodes_by_new_key

    cluster = config_data["cluster"]
    cluster["master_node"] = self.GetNewNodeIndex(nodes_by_old_key,
                                                  cluster["master_node"],
                                                  new_key_field)

    for inst in config_data["instances"].values():
      inst["primary_node"] = self.GetNewNodeIndex(nodes_by_old_key,
                                                  inst["primary_node"],
                                                  new_key_field)

    for disk in config_data["disks"].values():
      ChangeDiskNodeIndices(disk)

  @staticmethod
  def ChangeInstanceIndices(config_data, old_key_field, new_key_field):
    insts_by_old_key = {}
    insts_by_new_key = {}
    for (_, inst) in config_data["instances"].items():
      insts_by_old_key[inst[old_key_field]] = inst
      insts_by_new_key[inst[new_key_field]] = inst

    config_data["instances"] = insts_by_new_key

  @OrFail("Changing node indices")
  def UpgradeNodeIndices(self):
    self.ChangeNodeIndices(self.config_data, "name", "uuid")

  @OrFail("Changing instance indices")
  def UpgradeInstanceIndices(self):
    self.ChangeInstanceIndices(self.config_data, "name", "uuid")

  @OrFail("Adding filters")
  def UpgradeFilters(self):
    # pylint can't infer config_data type
    # pylint: disable=E1103
    filters = self.config_data.get("filters", None)
    if not filters:
      self.config_data["filters"] = {}

  @OrFail("Set top level disks")
  def UpgradeTopLevelDisks(self):
    """Upgrades the disks as config top level citizens."""
    if "instances" not in self.config_data:
      raise Error("Can't find the 'instances' key in the configuration!")

    if "disks" in self.config_data:
      # Disks are already top level citizens
      return

    self.config_data["disks"] = dict()
    for iobj in self.config_data["instances"].values():
      disk_uuids = []
      for disk in iobj["disks"]:
        duuid = disk["uuid"]
        disk["serial_no"] = 1
        # Instances may not have the ctime value, and the Haskell serialization
        # will have set it to zero.
        disk["ctime"] = disk["mtime"] = iobj.get("ctime", 0)
        self.config_data["disks"][duuid] = disk
        disk_uuids.append(duuid)
      iobj["disks"] = disk_uuids

  @OrFail("Removing disk template")
  def UpgradeDiskTemplate(self):
    if "instances" not in self.config_data:
      raise Error("Can't find the 'instances' dictionary in the configuration.")
    instances = self.config_data["instances"]
    for inst in instances.values():
      if "disk_template" in inst:
        del inst["disk_template"]

  # The following function is based on a method of class Disk with the same
  # name, but adjusted to work with dicts and sets.
  def _ComputeAllNodes(self, disk):
    """Recursively compute nodes given a top device."""
    nodes = set()
    if disk["dev_type"] in constants.DTS_DRBD:
      nodes = set(disk["logical_id"][:2])
    for child in disk.get("children", []):
      nodes |= self._ComputeAllNodes(child)
    return nodes

  def _RecursiveUpdateNodes(self, disk, nodes):
    disk["nodes"] = nodes
    for child in disk.get("children", []):
      self._RecursiveUpdateNodes(child, nodes)

  @OrFail("Upgrading disk nodes")
  def UpgradeDiskNodes(self):
    """Specify the nodes from which a disk is accessible in its definition.

    For every disk that is attached to an instance, get the UUIDs of the nodes
    that it's accessible from. There are three main cases:
    1) Internally mirrored disks (DRBD):
    These disks are accessible from two nodes, so the nodes list will include
    these. Their children (data, meta) are also accessible from two nodes,
    therefore they will inherit the nodes of the parent.
    2) Externally mirrored disks (Blockdev, Ext, Gluster, RBD, Shared File):
    These disks should be accessible from any node in the cluster, therefore the
    nodes list will be empty.
    3) Single-node disks (Plain, File):
    These disks are accessible from one node only, therefore the nodes list will
    consist only of the primary instance node.
    """
    disks = self.config_data["disks"]
    for instance in self.config_data["instances"].values():
      # Get all disk nodes for an instance
      instance_node = set([instance["primary_node"]])
      disk_nodes = set()
      for disk_uuid in instance["disks"]:
        disk_nodes |= self._ComputeAllNodes(disks[disk_uuid])
      all_nodes = list(instance_node | disk_nodes)

      # Populate the `nodes` list field of each disk.
      for disk_uuid in instance["disks"]:
        disk = disks[disk_uuid]
        if "nodes" in disk:
          # The "nodes" field has already been added for this disk.
          continue

        if disk["dev_type"] in constants.DTS_INT_MIRROR:
          self._RecursiveUpdateNodes(disk, all_nodes)
        elif disk["dev_type"] in (constants.DT_PLAIN, constants.DT_FILE):
          disk["nodes"] = all_nodes
        else:
          disk["nodes"] = []

  def UpgradeAll(self):
    self.config_data["version"] = version.BuildVersion(TARGET_MAJOR,
                                                       TARGET_MINOR, 0)
    self.UpgradeRapiUsers()
    self.UpgradeWatcher()
    steps = [self.UpgradeFileStoragePaths,
             self.UpgradeNetworks,
             self.UpgradeCluster,
             self.UpgradeGroups,
             self.UpgradeInstances,
             self.UpgradeTopLevelDisks,
             self.UpgradeNodeIndices,
             self.UpgradeInstanceIndices,
             self.UpgradeFilters,
             self.UpgradeDiskNodes,
             self.UpgradeDiskTemplate]
    for s in steps:
      s()
    return not self.errors

  # DOWNGRADE ------------------------------------------------------------

  @OrFail("Adding xen_cmd parameter")
  def DowngradeXenSettings(self):
    """Re-adds the xen_cmd setting to the configuration.

    """
    # pylint: disable=E1103
    # Because config_data is a dictionary which has the get method.
    cluster = self.config_data.get("cluster", None)
    if cluster is None:
      raise Error("Can't find the cluster entry in the configuration")

    hvparams = cluster.get("hvparams", None)
    if hvparams is None:
      return

    variants = [constants.HT_XEN_PVM, constants.HT_XEN_HVM]
    for variant in variants:
      if variant in hvparams:
        hvparams[variant]["xen_cmd"] = "xl"

  @OrFail("Removing the rbd/user-id and namespace parameter")
  def DowngradeRbdSettings(self):
    """Remove rbd/user-id and namespace parameters if set

    """
    def _removeRbdSetting(data, setting):
      diskparams = data.get("diskparams", None)
      if diskparams is None:
        return

      rbdparams = diskparams.get("rbd", None)
      if rbdparams is None:
        return

      if setting in rbdparams:
        rbdparams.pop(setting)

    # pylint: disable=E1103
    # Because config_data is a dictionary which has the get method.
    cluster = self.config_data.get("cluster", None)
    if cluster is None:
      raise Error("Can't find the cluster entry in the configuration")

    for setting in ["user-id", "namespace"]:
      _removeRbdSetting(cluster, setting)

    nodegroups = self.config_data.get("nodegroups", None)
    if nodegroups is None:
      raise Error("Can't find the cluster entry in the configuration")
    for setting in ["user-id", "namespace"]:
      _removeRbdSetting(nodegroups, setting)

  @OrFail("Removing the virtio_disk_iothreads parameter")
  def DowngradeIothreadSettings(self):
    """Remove the virtio_disk_iothreads parameter

    """
    self._GenericHVParamRemove("virtio_disk_iothreads")

  @OrFail("Removing the serial_console_variant parameter")
  def DowngradeSerialConsoleVariant(self):
    """Remove the serial_console_variant parameter

    """
    self._GenericHVParamRemove("serial_console_variant")

  def _GenericHVParamRemove(self, hvparam):
    """Generic removal of a HV parameter

    """
    cluster = self.config_data.get("cluster", None)
    hvparams = cluster.get("hvparams", None)
    if hvparams is not None:
      kvm_params = hvparams.get("kvm", None)
      if kvm_params is not None and hvparam in kvm_params:
        kvm_params.pop(hvparam)

    instances = self.config_data.get("instances", None)
    for inst in instances:
      inst_hvparams = instances[inst].get("hvparams", None)
      if hvparams is not None and hvparam in inst_hvparams:
        inst_hvparams.pop(hvparam)

  @OrFail("Removing the boot_type and ovmf_code/ovmf_vars parameters")
  def DowngradeBootType(self):
    """Remove the KVM boot_type and ovmf_code/ovmf_vars hvparams.

    These parameters were introduced with 4.0 (boot_type + UEFI/OVMF support);
    older Ganeti versions do not know them, so strip them from the cluster
    defaults and from every instance's hvparam overrides.

    The Disk.role field also has to go: it was introduced with 4.0, and
    older Ganeti versions reject dicts with unknown parameters when loading
    objects (ValidatedSlots raises a TypeError), so a downgraded
    configuration carrying "role" would make 3.1 tools crash on startup.
    Firmware disks do not exist pre-4.0 anyway, so plain removal is safe.

    """
    # pylint: disable=E1103
    # Because config_data is a dictionary which has the get method.
    new_hvparams = [constants.HV_BOOT_TYPE, constants.HV_OVMF_CODE,
                    constants.HV_OVMF_VARS]

    cluster = self.config_data.get("cluster", None)
    if cluster is None:
      raise Error("Can't find the cluster entry in the configuration")

    kvm_hvparams = cluster.get("hvparams", {}).get(constants.HT_KVM, None)
    if kvm_hvparams is not None:
      for param in new_hvparams:
        kvm_hvparams.pop(param, None)

    for iobj in self.config_data.get("instances", {}).values():
      ihvparams = iobj.get("hvparams", None)
      if ihvparams is not None:
        for param in new_hvparams:
          ihvparams.pop(param, None)

    # Disk.role was introduced with 4.0 as well; older versions reject the
    # parameter on load (see docstring), so remove it everywhere disks are
    # stored: as top-level citizens (keyed by UUID) and, for configurations
    # that predate that layout, in the per-instance disk lists. Children
    # (e.g. a DRBD disk's data/meta volumes) carry the field as well and
    # are loaded recursively by older versions, so recurse into them.
    for disk in self.config_data.get("disks", {}).values():
      self._StripDiskRole(disk)
    for iobj in self.config_data.get("instances", {}).values():
      for disk in iobj.get("disks", []):
        self._StripDiskRole(disk)

  @staticmethod
  def _StripDiskRole(disk):
    if isinstance(disk, dict):
      disk.pop("role", None)
      for child in disk.get("children", []):
        CfgUpgrade._StripDiskRole(child)

  @staticmethod
  def _DiskHasRole(disk, role):
    """Whether C{disk} or any of its children carries C{role}.

    Children (e.g. a DRBD disk's data/meta volumes) load recursively in
    older versions, so a matching child counts as much as a matching root.
    """
    if not isinstance(disk, dict):
      return False
    if disk.get("role") == role:
      return True
    return any(CfgUpgrade._DiskHasRole(child, role)
               for child in disk.get("children", []))

  def CheckDowngradeUefi(self):
    """Refuse the downgrade if the configuration still uses OVMF boot.

    Two 4.0 features cannot survive a downgrade to the previous major
    version (3.1):

    - an instance pinned to an OVMF boot mode ('uefi' or
      'direct_kernel_uefi') would silently fall back to BIOS boot,
      bricking guests that cannot boot that way;
    - a firmware disk (a Disk with role 'firmware', kept in place even
      after switching boot_type away from OVMF because it holds the
      precious OVMF NVRAM) would lose its role, and on a later re-upgrade
      its ipolicy exemption, leaving a configuration that no version
      handles cleanly.

    Raise L{Error} naming the offending instances (or, for firmware disks
    detached from every instance, their UUIDs) so the operator can fix
    them up before re-running the downgrade.

    """
    # pylint: disable=E1103
    # Because config_data is a dictionary which has the get method.
    ovmf_modes = (constants.HT_BOOT_UEFI, constants.HT_BOOT_DIRECT_KERNEL_UEFI)

    instances = self.config_data.get("instances", {})
    top_disks = self.config_data.get("disks", {})

    ovmf_instances = set()
    firmware_disk_owners = set()
    referenced_uuids = set()

    for iuuid, iobj in instances.items():
      iname = iobj.get("name", iuuid)
      if (iobj.get("hypervisor", constants.HT_KVM) == constants.HT_KVM and
          (iobj.get("hvparams", {}) or {}).get(
            constants.HV_BOOT_TYPE) in ovmf_modes):
        ovmf_instances.add(iname)

      for dref in iobj.get("disks", []):
        if isinstance(dref, dict):
          # Legacy layout: full disk dicts inline in the instance's disk
          # list (they may carry no uuid at all).
          if self._DiskHasRole(dref, constants.DR_ROLE_FIRMWARE):
            firmware_disk_owners.add(iname)
        else:
          # Current layout: disk UUIDs resolved against the top-level
          # disks dict.
          referenced_uuids.add(dref)
          if dref in top_disks and self._DiskHasRole(
              top_disks[dref], constants.DR_ROLE_FIRMWARE):
            firmware_disk_owners.add(iname)

    orphan_firmware_uuids = sorted(
      duuid for duuid, disk in top_disks.items()
      if duuid not in referenced_uuids and
      self._DiskHasRole(disk, constants.DR_ROLE_FIRMWARE))

    if ovmf_instances or firmware_disk_owners or orphan_firmware_uuids:
      raise Error(
        "Cannot downgrade to %d.%d: the configuration still uses UEFI/OVMF "
        "features that are not supported by that version.\n"
        "Instances with an OVMF boot type (boot_type 'uefi' or "
        "'direct_kernel_uefi'): %s\n"
        "Instances with a firmware disk (holding the OVMF NVRAM): %s\n"
        "Firmware disks not attached to any instance (by UUID): %s\n"
        "Switch the instances to 'bios' or 'direct_kernel' boot and remove "
        "any firmware disks before re-running the downgrade." %
        (DOWNGRADE_MAJOR, DOWNGRADE_MINOR,
         ", ".join(sorted(ovmf_instances)) or "none",
         ", ".join(sorted(firmware_disk_owners)) or "none",
         ", ".join(orphan_firmware_uuids) or "none"))

  def DowngradeAll(self):
    self.config_data["version"] = version.BuildVersion(DOWNGRADE_MAJOR,
                                                       DOWNGRADE_MINOR, 0)

    self.DowngradeXenSettings()
    self.DowngradeRbdSettings()
    self.DowngradeIothreadSettings()
    self.DowngradeSerialConsoleVariant()
    self.DowngradeBootType()
    return not self.errors

  def _ComposePaths(self):
    # We need to keep filenames locally because they might be renamed between
    # versions.
    self.opts.data_dir = os.path.abspath(self.opts.data_dir)
    self.opts.CONFIG_DATA_PATH = self.opts.data_dir + "/config.data"
    self.opts.SERVER_PEM_PATH = self.opts.data_dir + "/server.pem"
    self.opts.CLIENT_PEM_PATH = self.opts.data_dir + "/client.pem"
    self.opts.KNOWN_HOSTS_PATH = self.opts.data_dir + "/known_hosts"
    self.opts.RAPI_CERT_FILE = self.opts.data_dir + "/rapi.pem"
    self.opts.SPICE_CERT_FILE = self.opts.data_dir + "/spice.pem"
    self.opts.SPICE_CACERT_FILE = self.opts.data_dir + "/spice-ca.pem"
    self.opts.RAPI_USERS_FILE = self.opts.data_dir + "/rapi/users"
    self.opts.RAPI_USERS_FILE_PRE24 = self.opts.data_dir + "/rapi_users"
    self.opts.CONFD_HMAC_KEY = self.opts.data_dir + "/hmac.key"
    self.opts.CDS_FILE = self.opts.data_dir + "/cluster-domain-secret"
    self.opts.SSCONF_MASTER_NODE = self.opts.data_dir + "/ssconf_master_node"
    self.opts.WATCHER_STATEFILE = self.opts.data_dir + "/watcher.data"
    self.opts.FILE_STORAGE_PATHS_FILE = (self.opts.conf_dir +
                                         "/file-storage-paths")

  def _AskUser(self):
    if not self.opts.force:
      if self.opts.downgrade:
        usertext = ("The configuration is going to be DOWNGRADED "
                    "to version %s.%s. Some configuration data might be "
                    " removed if they don't fit"
                    " in the old format. Please make sure you have read the"
                    " upgrade notes (available in the UPGRADE file and included"
                    " in other documentation formats) to understand what they"
                    " are. Continue with *DOWNGRADING* the configuration?" %
                    (DOWNGRADE_MAJOR, DOWNGRADE_MINOR))
      else:
        usertext = ("Please make sure you have read the upgrade notes for"
                    " Ganeti %s (available in the UPGRADE file and included"
                    " in other documentation formats). Continue with upgrading"
                    " configuration?" % constants.RELEASE_VERSION)
      if not cli.AskUser(usertext):
        sys.exit(constants.EXIT_FAILURE)

  def _Downgrade(self, config_major, config_minor, config_version,
                 config_revision):
    if not ((config_major == TARGET_MAJOR and config_minor == TARGET_MINOR) or
            (config_major == DOWNGRADE_MAJOR and
             config_minor == DOWNGRADE_MINOR)):
      raise Error("Downgrade supported only from the latest version (%s.%s),"
                  " found %s (%s.%s.%s) instead" %
                  (TARGET_MAJOR, TARGET_MINOR, config_version, config_major,
                   config_minor, config_revision))
    # Refuse before touching anything: an OVMF instance or a firmware
    # disk cannot survive the downgrade (see CheckDowngradeUefi), and
    # aborting here keeps the configuration completely untouched.
    self.CheckDowngradeUefi()
    if not self.DowngradeAll():
      raise Error("Downgrade failed:\n%s" % "\n".join(self.errors))

  def _TestLoadingConfigFile(self):
    # test loading the config file
    all_ok = True
    if not (self.opts.dry_run or self.opts.no_verify):
      logging.info("Testing the new config file...")
      cfg = config.ConfigWriter(cfg_file=self.opts.CONFIG_DATA_PATH,
                                accept_foreign=self.opts.ignore_hostname,
                                offline=True)
      # if we reached this, it's all fine
      vrfy = cfg.VerifyConfig()
      if vrfy:
        logging.error("Errors after conversion:")
        for item in vrfy:
          logging.error(" - %s", item)
        all_ok = False
      else:
        logging.info("File loaded successfully after upgrading")
      del cfg

    if self.opts.downgrade:
      action = "downgraded"
      out_ver = "%s.%s" % (DOWNGRADE_MAJOR, DOWNGRADE_MINOR)
    else:
      action = "upgraded"
      out_ver = constants.RELEASE_VERSION
    if all_ok:
      cli.ToStderr("Configuration successfully %s to version %s.",
                   action, out_ver)
    else:
      cli.ToStderr("Configuration %s to version %s, but there are errors."
                   "\nPlease review the file.", action, out_ver)

#!/usr/bin/env python3

# Copyright (C) 2023-2026, Advanced Micro Devices, Inc.  All rights reserved.
#
# Author:
#       Raju Kumar Pothuraju <rajukumar.pothuraju@amd.com>
#
# SPDX-License-Identifier: MIT

import logging
import os
import re
import pathlib
import common_utils
import yaml_utils
import project_config
import post_process_config
import multiconfigs
import kconfig_syshw
import lopper_utils

logger = logging.getLogger('Gen-Machineconf')

class sdtGenerateMultiConfigFiles(multiconfigs.GenerateMultiConfigFiles):
    def GenZephyrPolicyDts(self, dts_file):
        """Generate optional Zephyr linker and MPU policy artifacts."""
        self.zephyr_linker_script = ''
        if not self.os_hint.startswith('zephyr'):
            return dts_file

        domain_name, domain_config, merged_config = \
            yaml_utils.GetMergedDomainConfig(
                self.cpuname, self.cpu, self.os_hint,
                self.args.domain_file)
        if not domain_name:
            return dts_file

        linker_config = domain_config.get('linker')
        has_mpu_policy = yaml_utils.DomainHasZephyrMpuPolicy(
            domain_config, merged_config)
        if linker_config is None and not has_mpu_policy:
            return dts_file

        zephyr_version = domain_config.get('zephyr-version')
        if not zephyr_version:
            raise Exception(
                f'Zephyr domain {domain_name} has policy data without '
                'zephyr-version')

        domain_path = f'/domains/{domain_name}'
        assist_args = (f'--domain={domain_path} '
                       f'--zephyr-version={zephyr_version}')

        # The linker assist must consume the policy before the MPU assist
        # removes transformation-only mpu-policy properties from its output.
        if linker_config is not None:
            if not isinstance(linker_config, dict):
                raise Exception(
                    f'Invalid linker configuration for Zephyr domain '
                    f'{domain_name}')

            linker_name = linker_config.get('linker_file_output_name', '')
            if not linker_name:
                raise Exception(
                    f'Zephyr domain {domain_name} has linker configuration '
                    'without linker_file_output_name')
            if os.path.isabs(linker_name):
                raise Exception(
                    f'Absolute linker_file_output_name is not supported: '
                    f'{linker_name}')

            linker_dir = os.path.realpath(
                os.path.join(self.args.dts_path, 'linker-files'))
            linker_file = os.path.realpath(
                os.path.join(linker_dir, linker_name))
            if os.path.commonpath([linker_dir, linker_file]) != linker_dir:
                raise Exception(
                    f'linker_file_output_name escapes linker-files: '
                    f'{linker_name}')

            common_utils.CreateDir(os.path.dirname(linker_file))
            common_utils.RemoveFile(linker_file)
            linker_dts = os.path.join(
                self.args.work, f'{self.cpuname}-linker.dts')
            logger.debug('Generating Zephyr linker file %s', linker_file)
            result = lopper_utils.RunLopperUsingDomainFile(
                [], self.args.work, self.args.dts_path, dts_file,
                linker_dts, '', f'zephyr_linker {assist_args}',
                run_dir=linker_dir)
            if lopper_utils.LopperAssistFailed(result):
                raise Exception(
                    f'Zephyr linker assist failed for domain {domain_name}')
            if not os.path.isfile(linker_file):
                raise Exception(
                    'Zephyr linker assist did not generate expected output: '
                    f'{linker_file}')
            self.zephyr_linker_script = linker_name

        if has_mpu_policy:
            mpu_dts = os.path.join(
                self.args.work, f'{self.cpuname}-mpu.dts')
            logger.debug('Generating Zephyr MPU policy for domain %s',
                         domain_name)
            result = lopper_utils.RunLopperUsingDomainFile(
                [], self.args.work, self.args.dts_path, dts_file,
                mpu_dts, '', f'zephyr_mpu {assist_args}')
            if lopper_utils.LopperAssistFailed(result):
                raise Exception(
                    f'Zephyr MPU assist failed for domain {domain_name}')
            if not os.path.isfile(mpu_dts):
                raise Exception(
                    'Zephyr MPU assist did not generate expected output: '
                    f'{mpu_dts}')
            return mpu_dts

        return dts_file

    def ZephyrLinkerConfig(self):
        """Return the generated linker setting for a Zephyr config."""
        linker_name = getattr(self, 'zephyr_linker_script', '')
        if not linker_name:
            return ''
        return ('ZEPHYR_SDT_LINKER_SCRIPT = '
                f'"${{CONFIG_DTFILE_DIR}}/linker-files/{linker_name}"\n')

    def GenOpenampDts(self, ps_dts_file, subcommand_args=''):
        """
        Generate OpenAMP device tree source file for the specified CPU.
        This method checks if OpenAMP is enabled for the current CPU by merging
        domain YAML files and checking for OpenAMP configuration.

        Returns:
            str: The path to the generated OpenAMP DTS file or the original DTS file
                 if OpenAMP is not enabled.
        """
        openamp_domain = yaml_utils.IsOpenampEnabledInDomains(self.cpuname, self.cpu,
                                        self.os_hint, self.args.domain_file)
        if not openamp_domain:
            return ps_dts_file
        logger.debug(f'Generating OpenAMP DTS for core {self.cpuname} {self.core}')
        # Generate Domain specific dts file
        openamp_dts_file = os.path.join(self.args.work, f'{self.cpuname}-openamp.dts')
        lopper_utils.RunLopperUsingDomainFile([], self.args.work, self.args.dts_path,
                                ps_dts_file, openamp_dts_file, '',
                                f'openamp {self.cpuname} {subcommand_args}')
        return openamp_dts_file

    def GenDTSWithYaml(self):
        """
        Generates a Device Tree Source (DTS) file based on the provided YAML hardware and domain files.

        This method determines the domain name from the specified domain files, sanitizes it for use as a filename,
        and then generates a DTS file using the Lopper tool. If no valid domain name is found, it logs a debug message.

        Returns:
            str: The path to the generated or selected DTS file.
        """
        # Generate the per-domain serial chosen dtsi for the user-selected UART
        # and merge it into the SDT. This runs for every device-tree multiconfig
        # and returns the base DTS (the SDT with the chosen console applied, or
        # the original SDT when no override is needed).
        syshw_file = os.path.join(self.args.output, 'sys_hw_data.yaml')
        ipinfo_file = os.path.join(project_config.GenMachineScriptsPath(),
                                   'data', 'sdt_ipinfo.yaml')
        hw_file = lopper_utils.GenSerialChosenDtsi(
                                         self.args.work, self.args.dts_path,
                                         self.mcname, self.system_conffile,
                                         syshw_file, ipinfo_file,
                                         self.args.hw_file,
                                         is_linux=self.os_hint.startswith('linux'),
                                         is_zephyr=self.os_hint.startswith('zephyr'))

        dts_file = hw_file
        domain_name = ''
        for _file in self.args.domain_file.split():
            # The second value from GetDomainName is intentionally ignored
            domain_name, _ = yaml_utils.GetDomainName(self.cpuname, self.cpu, self.os_hint, _file)
            if domain_name:
                break

        if domain_name:
            # Sanitize domain_name to avoid invalid filename characters
            sanitized_domain_name = re.sub(r'[^A-Za-z0-9_\-]', '_', domain_name.lower())
            sanitized_dts_file = os.path.join(self.args.work, '%s.dts' % sanitized_domain_name)
            dts_file = lopper_utils.RunLopperGenDomainDTS(self.args.work, self.args.dts_path, hw_file,
                                  sanitized_dts_file, '/domains/%s' % domain_name,
                                  self.args.domain_file.split(), self.system_conffile)
        else:
            logger.debug(f'No domain for cpu {self.cpuname} in any domain files')

        return dts_file

    def GenDomainDTS(self, dts_file, lopdts):
        # Build device tree
        lopper_args = ''
        domain_files = [lopdts]
        # The baremetal ttcps driver expects each TTC counter as a separate
        # node (one driver instance per counter). Split the cdns,ttc nodes,
        # as the embeddedsw BSP flow (create_bsp.py) does. Zephyr uses one
        # node per TTC block, like Linux, so leave its tree as it is.
        if not self.os_hint.startswith('zephyr'):
            domain_files.append('lop-ttc-split.dts')
        subcommand_args = f'gen_domain_dts {self.cpuname}'
        #TODO: xilpm fails with domain dts for zynqmp platform, revert this once its fixed in lopper
        if self.args.soc_family == 'zynqmp' and self.os_hint == 'fsbl':
            subcommand_args = ''

        # Generate the DTs file using user specified domain yaml file
        DTSFile = self.GenDTSWithYaml()

        # Generate OpenAMP DTS if applicable
        openamp_args = ''
        if self.os_hint.startswith('zephyr'):
            openamp_args = 'zephyr_dt'
        DTSFile = self.GenOpenampDts(DTSFile, openamp_args)
        DTSFile = self.GenZephyrPolicyDts(DTSFile)

        lopper_utils.RunLopperUsingDomainFile(domain_files, self.args.work, self.args.dts_path,
                                DTSFile, dts_file, lopper_args, subcommand_args)

        # Return domain specific full dts file if domain file specified
        return DTSFile

    def GenLibxilFeatures(self, lopdts, extra_conf=''):
        mc_filename = "%s-%s" % (self.args.machine, self.mcname)
        dts_file = os.path.join(self.args.dts_path, '%s.dts' % mc_filename)
        conf_file = os.path.join(self.args.config_dir,
                                 'multiconfig', '%s.conf' % mc_filename)
        libxil = os.path.join(self.args.bbconf_dir,
                              '%s-libxil.conf' % mc_filename)
        features = os.path.join(self.args.bbconf_dir,
                                '%s-features.conf' % mc_filename)
        domain_dts_file = self.GenDomainDTS(dts_file, lopdts)
        lopper_args = ''
        # Build baremetal multiconfig
        lopper_utils.GetLopperBaremetalDrvList(self.cpuname, self.args.work, self.args.dts_path,
                                  domain_dts_file, lopper_args)

        common_utils.RenameFile(os.path.join(
            self.args.work, 'libxil.conf'), libxil)
        common_utils.RenameFile(os.path.join(
            self.args.work, 'distro.conf'), features)
        common_utils.ReplaceStrFromFile(
            features, 'DISTRO_FEATURES', 'MACHINE_FEATURES')
        conf_file_str  = 'CONFIG_DTFILE = "${CONFIG_DTFILE_DIR}/%s"\n' % os.path.basename(dts_file)
        lopper_utils.IncludeCustomDtsi(self.args.work, self.mcname, dts_file, self.system_conffile)
        conf_file_str += 'ESW_MACHINE = "%s"\n' % self.cpuname
        conf_file_str += extra_conf
        common_utils.AddStrToFile(conf_file, conf_file_str, mode='a+')

    def CortexA9Baremetal(self):
        extra_conf_str = ''
        if self.os_hint == 'fsbl':
            logger.info('Generating cortex-a9 baremetal configuration for FSBL')
            missing_files = []
            for psu_init_f in ['ps7_init.c', 'ps7_init.h']:
                if not os.path.exists(os.path.join(
                        self.args.psu_init_path, psu_init_f)):
                    missing_files.append(psu_init_f)
            if missing_files:
                # Only error no exception as it is a build dependency
                logger.error('Unable to find %s in %s' %
                            (', '.join(missing_files), self.args.psu_init_path))
        else:
            logger.info(
                'Generating cortex-a9 baremetal configuration for core %s [ %s ]' % (self.core, self.domain))

        self.GenLibxilFeatures('', extra_conf_str)

    def CortexA53Baremetal(self):
        extra_conf_str = ''
        if self.os_hint == 'fsbl':
            logger.info('Generating cortex-a53 baremetal configuration for FSBL')
            missing_files = []
            for psu_init_f in ['psu_init.c', 'psu_init.h']:
                if not os.path.exists(os.path.join(
                        self.args.psu_init_path, psu_init_f)):
                    missing_files.append(psu_init_f)
            if missing_files:
                # Only error no exception as it is a build dependency
                logger.error('Unable to find %s in %s' % (
                        ', '.join(missing_files), self.args.psu_init_path))
        else:
            logger.info(
                'Generating cortex-a53 baremetal configuration for core %s [ %s ]' % (self.core, self.domain))

        self.GenLibxilFeatures('lop-a53-imux.dts', extra_conf_str)

    def CortexA72Baremetal(self):
        logger.info(
            'Generating cortex-a72 baremetal configuration for core %s [ %s ]' % (self.core, self.domain))
        self.GenLibxilFeatures('lop-a72-imux.dts')

    def CortexA78Baremetal(self):
        logger.info(
            'Generating cortex-a78 baremetal configuration for core %s [ %s ]' % (self.core, self.domain))
        self.GenLibxilFeatures('lop-a78-imux.dts')

    def CortexR5Baremetal(self):
        extra_conf_str = ''
        if self.os_hint == 'fsbl':
            logger.info('Generating cortex-r5 baremetal configuration for FSBL')
            missing_files = []
            for psu_init_f in ['psu_init.c', 'psu_init.h']:
                if not os.path.exists(os.path.join(
                        self.args.psu_init_path, psu_init_f)):
                    missing_files.append(psu_init_f)
            if missing_files:
                # Only error no exception as it is a build dependency
                logger.error('Unable to find %s in %s' % (
                        ', '.join(missing_files), self.args.psu_init_path))
        else:
            logger.info(
                'Generating cortex-r5 baremetal configuration for core %s [ %s ]' % (self.core, self.domain))

        self.GenLibxilFeatures('lop-r5-imux.dts', extra_conf_str)

    def CortexR52Baremetal(self):
        logger.info(
                'Generating cortex-r52 baremetal configuration for core %s [ %s ]' % (self.core, self.domain))
        self.GenLibxilFeatures('lop-r52-imux.dts')

    def CortexA53FreeRtos(self):
        logger.info(
            'Generating cortex-a53 FreeRTOS configuration for core %s [ %s ]' % (self.core, self.domain))

        self.GenLibxilFeatures('lop-a53-imux.dts')

    def CortexA9FreeRtos(self):
        logger.info(
            'Generating cortex-a9 FreeRTOS configuration for core %s [ %s ]' % (self.core, self.domain))

        self.GenLibxilFeatures('')

    def CortexA72FreeRtos(self):
        logger.info(
            'Generating cortex-a72 FreeRTOS configuration for core %s [ %s ]' % (self.core, self.domain))

        self.GenLibxilFeatures('lop-a72-imux.dts')

    def CortexA78FreeRtos(self):
        logger.info(
            'Generating cortex-a78 FreeRTOS configuration for core %s [ %s ]' % (self.core, self.domain))

        self.GenLibxilFeatures('lop-a78-imux.dts')

    def CortexR5FreeRtos(self):
        logger.info(
            'Generating cortex-r5 FreeRTOS configuration for core %s [ %s ]' % (self.core, self.domain))
        self.GenLibxilFeatures('lop-r5-imux.dts')

    def CortexR52FreeRtos(self):
        logger.info(
            'Generating cortex-r52 FreeRTOS configuration for core %s [ %s ]' % (self.core, self.domain))
        self.GenLibxilFeatures('lop-r52-imux.dts')

    def CortexZephyr(self):
        # Map each supported cpu to its imux lop file explicitly so an
        # unexpected cpu is caught rather than silently deriving a wrong name.
        CortexLopMap = {
            'arm,cortex-a53' : 'lop-a53-imux.dts',
            'arm,cortex-a72' : 'lop-a72-imux.dts',
            'arm,cortex-a78' : 'lop-a78-imux.dts',
            'arm,cortex-r5'  : 'lop-r5-imux.dts',
            'arm,cortex-r52' : 'lop-r52-imux.dts',
        }
        lopdts = CortexLopMap.get(self.cpu, '')
        cpu_label = self.cpu.replace('arm,', '')
        logger.info(
            'Generating %s Zephyr configuration for core %s [ %s ]' % (cpu_label, self.core, self.domain))
        # Generate Domain specific dts file
        mc_filename = "%s-%s" % (self.args.machine, self.mcname)
        ZephyrImuxDTS = os.path.join(self.args.work, '%s-imux.dts' % mc_filename)
        domain_dts_file = self.GenDomainDTS(ZephyrImuxDTS, lopdts)

        # Generate zephyr dt
        hw_dir = pathlib.Path(self.args.hw_file).parent
        ZephyrBoardDTS = os.path.join(self.args.dts_path, '%s.dts' % mc_filename)
        lopper_utils.RunLopperUsingDomainFile([], self.args.work, self.args.dts_path,
                                 ZephyrImuxDTS, ZephyrBoardDTS, '',
                                 f'zephyr_domain_dts {self.cpuname} {hw_dir}')
        lopper_utils.IncludeCustomDtsi(self.args.work, self.mcname, ZephyrBoardDTS, self.system_conffile)
        # Update multiconfig with dt file
        conf_file_str  = 'CONFIG_DTFILE = "${CONFIG_DTFILE_DIR}/%s"\n' % os.path.basename(ZephyrBoardDTS)
        conf_file_str += self.ZephyrLinkerConfig()
        conf_file = os.path.join(self.args.config_dir,
                                 'multiconfig', '%s.conf' % mc_filename)
        common_utils.AddStrToFile(conf_file, conf_file_str, mode='a+')

    def CortexA9Linux(self):
        mc_name = self.mcname
        if mc_name == '':
            dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    'cortexa9-linux.dts')
            conf_file = None
        else:
            dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    '%s.dts' % mc_name)
            conf_file = os.path.join(self.args.config_dir,
                                     'multiconfig', '%s.conf' % mc_name)
        self.GenLinuxDts = True
        self.MultiConfDict['LinuxDT'] = dts_file
        logger.info('Generating cortex-a9 Linux configuration [ %s ]' % self.domain)

        # Generate the DTs file using user specified domain yaml file
        DTSFile = self.GenDTSWithYaml()

        # Remove pl dt nodes from linux dts by running xlnx_overlay_pl_dt script
        # in lopper. This script provides full, dfx(static) pl overlays.
        ps_dts_file = ''
        if self.args.gen_pl_overlay:
            # Do not overwrite original SDT file during overlay processing, Instead
            # write out to a intermediate file in output directory and use this
            # file for lopper pl overlay operation.
            ps_dts_file = os.path.join(self.args.dts_path, '%s-no-pl.dts'
                                       % pathlib.Path(self.args.hw_file).stem)
            # Get Actual pl.dtso path
            hw_dir = pathlib.Path(self.args.hw_file).parent
            sdt_gen_pl_dtsi = os.path.join(hw_dir, 'pl.dtso')
            lopper_utils.RunLopperPlOverlaycommand(self.args.work, self.args.dts_path, sdt_gen_pl_dtsi, DTSFile,
                                      ps_dts_file, 'xlnx_overlay_pl_dt cortexa9-zynq %s'
                                      % (self.args.gen_pl_overlay),
                                      '-f', self.system_conffile)
            logger.info('pl-overlay [ %s ] is enabled for cortex-a9 file: %s and stored in intermediate ps dts file: %s'
                        % (self.args.gen_pl_overlay, self.args.hw_file, ps_dts_file))
            # Once RunLopperPlOverlaycommand API is executed pl.dtso will be
            # generated in lopper output directory. Hence copy pl.dtso from
            # output directory to dts_path/pl-overlay-{full|dfx} directory.
            # Later user can use this pl.dtso as input file to firmware recipes.
            lopper_utils.CopyPlOverlayfile(self.args.work, self.args.dts_path, self.args.gen_pl_overlay)
        else:
            ps_dts_file = DTSFile
            logger.debug('No pl-overlay is enabled for cortex-a9 Linux dts file: %s'
                         % ps_dts_file)

        # We need linux dts for with and without pl-overlay else without
        # cortexa9-linux.dts it fails to build.
        lop_files = []
        lopper_utils.RunLopperGenLinuxDts(self.args.work, self.args.dts_path, lop_files, ps_dts_file,
                            dts_file, 'gen_domain_dts %s linux_dt' % self.cpuname,
                            '-f')
        lopper_utils.IncludeCustomDtsi(self.args.work, self.mcname, dts_file, self.system_conffile)
        if conf_file:
            conf_file_str = 'CONFIG_DTFILE = "${CONFIG_DTFILE_DIR}/%s"\n' % os.path.basename(dts_file)
            common_utils.AddStrToFile(conf_file, conf_file_str, mode='a+')

    def CortexA53Linux(self):
        mc_name = self.mcname
        if mc_name == '':
            dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    'cortexa53-linux.dts')
            conf_file = None
        else:
            dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    '%s.dts' % mc_name)
            conf_file = os.path.join(self.args.config_dir,
                                     'multiconfig', '%s.conf' % mc_name)
        self.GenLinuxDts = True
        self.MultiConfDict['LinuxDT'] = dts_file
        logger.info('Generating cortex-a53 Linux configuration [ %s ]' % self.domain)
        # Remove pl dt nodes from linux dts by running xlnx_overlay_pl_dt script
        # in lopper. This script provides full, dfx(static) pl overlays.

        # Generate the DTs file using user specified domain yaml file
        DTSFile = self.GenDTSWithYaml()

        ps_dts_file = ''
        if self.args.gen_pl_overlay:
            # Do not overwrite original SDT file during overlay processing, Instead
            # write out to a intermediate file in output directory and use this
            # file for lopper pl overlay operation.
            ps_dts_file = os.path.join(self.args.dts_path, '%s-no-pl.dts'
                                       % pathlib.Path(self.args.hw_file).stem)
            # Get Actual pl.dtso path
            hw_dir = pathlib.Path(self.args.hw_file).parent
            sdt_gen_pl_dtsi = os.path.join(hw_dir, 'pl.dtso')
            lopper_utils.RunLopperPlOverlaycommand(self.args.work, self.args.dts_path, sdt_gen_pl_dtsi, DTSFile,
                                      ps_dts_file, 'xlnx_overlay_pl_dt cortexa53-zynqmp %s'
                                      % (self.args.gen_pl_overlay),
                                      '-f', self.system_conffile)
            logger.info('pl-overlay [ %s ] is enabled for cortex-a53 file: %s and stored in intermediate ps dts file: %s'
                        % (self.args.gen_pl_overlay, self.args.hw_file, ps_dts_file))
            # Once RunLopperPlOverlaycommand API is executed pl.dtso will be
            # generated in lopper output directory. Hence copy pl.dtso from
            # output directory to dts_path/pl-overlay-{full|dfx} directory.
            # Later user can use this pl.dtso as input file to firmware recipes.
            lopper_utils.CopyPlOverlayfile(self.args.work, self.args.dts_path, self.args.gen_pl_overlay)
        else:
            ps_dts_file = DTSFile
            logger.debug('No pl-overlay is enabled for cortex-a53 Linux dts file: %s'
                         % ps_dts_file)

        # Generate OpenAMP DTS if applicable
        ps_dts_file = self.GenOpenampDts(ps_dts_file, 'linux_dt')

        # We need linux dts for with and without pl-overlay else without
        # cortexa53-zynqmp-linux.dts it fails to build.
        lopper_args = '-f --enhanced '
        lop_files = ['lop-a53-imux.dts']
        lopper_utils.RunLopperGenLinuxDts(self.args.work, self.args.dts_path, lop_files, ps_dts_file,
                            dts_file, 'gen_domain_dts %s linux_dt' % self.cpuname,
                            lopper_args)
        lopper_utils.IncludeCustomDtsi(self.args.work, self.mcname, dts_file, self.system_conffile)
        if conf_file:
            conf_file_str = 'CONFIG_DTFILE = "${CONFIG_DTFILE_DIR}/%s"\n' % os.path.basename(dts_file)
            common_utils.AddStrToFile(conf_file, conf_file_str, mode='a+')

    def CortexA72Linux(self):
        mc_name = self.mcname
        if mc_name == '':
            dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    'cortexa72-linux.dts')
            conf_file = None
        else:
            dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    '%s.dts' % mc_name)
            conf_file = os.path.join(self.args.config_dir,
                                     'multiconfig', '%s.conf' % mc_name)
        self.GenLinuxDts = True
        self.MultiConfDict['LinuxDT'] = dts_file
        logger.info('Generating cortex-a72 Linux configuration [ %s ]' % self.domain)
        # Remove pl dt nodes from linux dts by running xlnx_overlay_pl_dt script
        # in lopper. This script provides full(segmented configuration),
        # dfx(static) pl overlays.

        # Generate the DTs file using user specified domain yaml file
        DTSFile = self.GenDTSWithYaml()

        ps_dts_file = ''
        if self.args.gen_pl_overlay:
            # Do not overwrite original SDT file during overlay processing, Instead
            # write out to a intermediate file in output directory and use this
            # file for lopper pl overlay operation.
            ps_dts_file = os.path.join(self.args.dts_path, '%s-no-pl.dts'
                                       % pathlib.Path(self.args.hw_file).stem)
            # Get Actual pl.dtso path
            hw_dir = pathlib.Path(self.args.hw_file).parent
            sdt_gen_pl_dtsi = os.path.join(hw_dir, 'pl.dtso')
            lopper_utils.RunLopperPlOverlaycommand(self.args.work, self.args.dts_path, sdt_gen_pl_dtsi, DTSFile,
                                      ps_dts_file, 'xlnx_overlay_pl_dt cortexa72-versal %s'
                                      % (self.args.gen_pl_overlay),
                                      '-f', self.system_conffile)
            logger.info('pl-overlay [ %s ] is enabled for cortex-a72 file: %s and stored in intermediate ps dts file: %s'
                        % (self.args.gen_pl_overlay, self.args.hw_file, ps_dts_file))
            # Once RunLopperPlOverlaycommand API is executed pl.dtso will be
            # generated in lopper output directory. Hence copy pl.dtso from
            # output directory to dts_path/pl-overlay-{full|dfx} directory.
            # Later user can use this pl.dtso as input file to firmware recipes.
            lopper_utils.CopyPlOverlayfile(self.args.work, self.args.dts_path, self.args.gen_pl_overlay)
        else:
            ps_dts_file = DTSFile
            logger.debug('No pl-overlay is enabled for cortex-a72 Linux dts file: %s'
                         % ps_dts_file)

        # Generate OpenAMP DTS if applicable
        ps_dts_file = self.GenOpenampDts(ps_dts_file, 'linux_dt')

        # We need linux dts for with and without pl-overlay else without
        # cortexa72-versal-linux.dts it fails to build.
        lopper_args = '-f --enhanced '
        lop_files = ['lop-a72-imux.dts']
        lopper_utils.RunLopperGenLinuxDts(self.args.work, self.args.dts_path, lop_files, ps_dts_file,
                            dts_file, 'gen_domain_dts %s linux_dt' % self.cpuname,
                            lopper_args)
        lopper_utils.IncludeCustomDtsi(self.args.work, self.mcname, dts_file, self.system_conffile)
        if conf_file:
            conf_file_str = 'CONFIG_DTFILE = "${CONFIG_DTFILE_DIR}/%s"\n' % os.path.basename(dts_file)
            common_utils.AddStrToFile(conf_file, conf_file_str, mode='a+')

    def CortexA78Linux(self):
        mc_name = self.mcname
        if mc_name == '':
            dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    'cortexa78-linux.dts')
            conf_file = None
        else:
            dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    '%s.dts' % mc_name)
            conf_file = os.path.join(self.args.config_dir,
                                     'multiconfig', '%s.conf' % mc_name)
        self.GenLinuxDts = True
        self.MultiConfDict['LinuxDT'] = dts_file
        logger.info('Generating cortex-a78 Linux configuration [ %s ]' % self.domain)
        # Remove pl dt nodes from linux dts by running xlnx_overlay_pl_dt script
        # in lopper. This script provides full(segmented configuration),
        # dfx(static) pl overlays.

        # Generate the DTs file using user specified domain yaml file
        DTSFile = self.GenDTSWithYaml()

        ps_dts_file = ''
        if self.args.gen_pl_overlay:
            # Do not overwrite original SDT file during overlay processing, Instead
            # write out to a intermediate file in output directory and use this
            # file for lopper pl overlay operation.
            ps_dts_file = os.path.join(self.args.dts_path, '%s-no-pl.dts'
                                       % pathlib.Path(self.args.hw_file).stem)
            # Get Actual pl.dtso path
            hw_dir = pathlib.Path(self.args.hw_file).parent
            sdt_gen_pl_dtsi = os.path.join(hw_dir, 'pl.dtso')
            lopper_utils.RunLopperPlOverlaycommand(self.args.work, self.args.dts_path, sdt_gen_pl_dtsi, DTSFile,
                                      ps_dts_file, 'xlnx_overlay_pl_dt cortexa78_0 %s'
                                      % (self.args.gen_pl_overlay),
                                      '-f', self.system_conffile)
            logger.info('pl-overlay [ %s ] is enabled for cortex-a78 file: %s and stored in intermediate ps dts file: %s'
                        % (self.args.gen_pl_overlay, self.args.hw_file, ps_dts_file))
            # Once RunLopperPlOverlaycommand API is executed pl.dtso will be
            # generated in lopper output directory. Hence copy pl.dtso from
            # output directory to dts_path/pl-overlay-{full|dfx} directory.
            # Later user can use this pl.dtso as input file to firmware recipes.
            lopper_utils.CopyPlOverlayfile(self.args.work, self.args.dts_path, self.args.gen_pl_overlay)
        else:
            ps_dts_file = DTSFile
            logger.debug('No pl-overlay is enabled for cortex-a78 Linux dts file: %s'
                         % ps_dts_file)

        # Generate OpenAMP DTS if applicable
        ps_dts_file = self.GenOpenampDts(ps_dts_file, 'linux_dt')

        # We need linux dts for with and without pl-overlay else without
        # cortexa78-versal-linux.dts it fails to build.
        lopper_args = ' -f --enhanced '
        lop_files = ['lop-a78-imux.dts']
        lopper_utils.RunLopperGenLinuxDts(self.args.work, self.args.dts_path, lop_files, ps_dts_file,
                            dts_file, 'gen_domain_dts %s linux_dt' % self.cpuname,
                            lopper_args)
        lopper_utils.IncludeCustomDtsi(self.args.work, self.mcname, dts_file, self.system_conffile)
        if conf_file:
            conf_file_str = 'CONFIG_DTFILE = "${CONFIG_DTFILE_DIR}/%s"\n' % os.path.basename(dts_file)
            common_utils.AddStrToFile(conf_file, conf_file_str, mode='a+')

    def MBRiscVLinux(self):
        dts_file = os.path.join(self.args.dts_path if self.args.dts_path else '',
                                    'microblaze-riscv-linux.dts')
        self.GenLinuxDts = True
        self.MultiConfDict['LinuxDT'] = dts_file
        logger.info('Generating microblaze riscv Linux configuration [ %s ]' % self.domain)

        # Generate the DTs file using user specified domain yaml file
        DTSFile = self.GenDTSWithYaml()

        # Generate Linux dts for Microblaze-V
        lopper_args = ' -f --enhanced '
        lop_files = []
        lopper_utils.RunLopperGenLinuxDts(self.args.work, self.args.dts_path, lop_files, DTSFile,
                            dts_file, 'gen_domain_dts %s linux_dt' % self.cpuname,
                            lopper_args)
        lopper_utils.IncludeCustomDtsi(self.args.work, self.mcname, dts_file, self.system_conffile)

    def MBRiscVZephyr(self):
        # Zephyr is the actual machine (primary domain) for 32-bit MB-V.
        mc_filename = 'microblaze-riscv-zephyr'
        DomainDTS = os.path.join(self.args.dts_path, '%s-domain.dts' % mc_filename)
        BoardDTS = os.path.join(self.args.dts_path, '%s-board.dts' % mc_filename)
        Mbv32Dts = os.path.join(self.args.dts_path, '%s.dts' % mc_filename)

        logger.info('Generating microblaze riscv %s configuration [ %s ]' % (self.os_hint, self.domain))
        # Generate Domain specific dts file
        domain_dts_file = self.GenDomainDTS(DomainDTS, 'lop-microblaze-riscv.dts')
        # Generate zephyr dt
        hw_dir = pathlib.Path(self.args.hw_file).parent
        lopper_utils.RunLopperUsingDomainFile(['lop-microblaze-riscv.dts'], self.args.work, self.args.dts_path,
                                 DomainDTS, BoardDTS, '',
                                 f'zephyr_domain_dts {self.cpuname} {hw_dir}')
        # Generate zephyr mbv32 dt
        lopper_utils.RunLopperUsingDomainFile(['lop-mbv-zephyr-intc.dts'], self.args.work, self.args.dts_path,
                                 BoardDTS, Mbv32Dts)
        lopper_utils.IncludeCustomDtsi(self.args.work, self.mcname, Mbv32Dts, self.system_conffile)
        # Lopper generates a single board_Kconfig.defconfig file, copy it next to
        # the dts so the machine conf can reference it.
        BoardKconfigDefconfig_S = os.path.join(self.args.work, 'board_Kconfig.defconfig')
        BoardKconfigDefconfig_D = os.path.join(self.args.dts_path, '%s-board_Kconfig.defconfig' % mc_filename)
        common_utils.CopyFile(BoardKconfigDefconfig_S, BoardKconfigDefconfig_D)
        # Register the generated DT, board Kconfig and Zephyr board so the
        # machine conf (yocto_machine) can reference them. The tune features are
        # reused from the generated microblaze-v.inc (same as the Linux path).
        _, zephyr_vars = self.ZephyrConfigurations('microblaze-v')
        board_match = re.search(r'ZEPHYR_BOARD = "([^"]+)"', zephyr_vars)
        self.MultiConfDict['ZephyrDT'] = Mbv32Dts
        self.MultiConfDict['ZephyrBoardKconfigDefconfig'] = BoardKconfigDefconfig_D
        self.MultiConfDict['ZephyrBoard'] = board_match.group(1) if board_match else ''
        self.MultiConfDict['ZephyrDefaultTune'] = 'microblaze-v'
        self.MultiConfDict['PrimaryOs'] = 'zephyr'

    def MBTuneFeatures(self):
        if self.MBTunesDone:
            return
        logger.info('Generating microblaze processor tunes')
        stdout = lopper_utils.RunLopperUsingDomainFile(['lop-microblaze-yocto.dts'],
                                          self.args.work, os.getcwd(), self.args.hw_file)
        microblaze_inc = os.path.join(self.args.bbconf_dir, 'microblaze.inc')
        common_utils.AddStrToFile(microblaze_inc, stdout[0])
        common_utils.AddStrToFile(microblaze_inc,
                                  '\nrequire conf/machine/include/xilinx-microblaze.inc\n',
                                  mode='a+')
        self.MBTunesDone = True

    def MBRiscVTuneFeatures(self):
        if self.MBVTunesDone:
            return
        logger.info('Generating microblaze riscv processor tunes')
        m_arch, xlen = project_config.GetMBVXlen(self.args.work, os.getcwd(),
                                                 self.args.hw_file)
        # Check if m_arch has 64-bit with 'f' but without 'd' extension
        if xlen == 64 and 'f' in m_arch and 'd' not in m_arch:
            logger.warning(f'MicroBlaze-V Tunes ({m_arch}) specifies single-precision '
                         f'floating-point (f) without double-precision (d) extension. '
                         f'This configuration is not supported by Glibc and may cause build failures.')

        microblaze_riscv_inc = os.path.join(self.args.bbconf_dir, 'microblaze-v.inc')
        if m_arch:
            if self.args.soc_family == 'microblaze-v':
                MBV_variables = ''
                # 32-bit MB-V is a primary Zephyr machine that does not require
                # the generic machine conf, so pull in the base tune definitions
                if xlen == 32:
                    MBV_variables += '\nrequire conf/machine/include/xilinx-microblaze-v.inc\n'
                MBV_variables += '\n# compatible = "xlnx,microblaze_v";\n'
                MBV_variables += f'TUNE_FEATURES:tune-microblaze-v = "${{@oe.tune.riscv_isa_to_tune("{m_arch}")}}"\n'
            else:
                MBV_variables = '\nrequire conf/machine/include/xilinx-microblaze-v.inc\n'
                MBV_variables += '\n# compatible = "xlnx,microblaze_v";\n'
                MBV_variables += f'TUNE_FEATURES:tune-microblaze-v = "${{@oe.tune.riscv_isa_to_tune("{m_arch}")}}"\n'
                MBV_variables += '\n# compatible = "xlnx,microblaze_v_asu";\n'
                MBV_variables += 'AVAILTUNES += "microblaze-v-asu"\n'
                MBV_variables += f'TUNE_FEATURES:tune-microblaze-v-asu = "${{@oe.tune.riscv_isa_to_tune("{m_arch}")}}"\n'
                MBV_variables += 'PACKAGE_EXTRA_ARCHS:tune-microblaze-v-asu = "${TUNE_RISCV_PKGARCH}"\n'
            common_utils.AddStrToFile(microblaze_riscv_inc, MBV_variables)
        self.MBVTunesDone = True

    def PmuMicroblaze(self):
        ''' pmu-microblaze is ALWAYS Baremetal, no domain'''
        logger.info('Generating microblaze baremetal configuration for ZynqMP PMU')
        self.MBTuneFeatures()
        extra_conf_str = ''
        self.GenLibxilFeatures('', extra_conf_str)

    def PmcMicroblaze(self):
        logger.info('Generating microblaze baremetal configuration for %s PMC (PLM)' % self.args.soc_family)
        self.MBTuneFeatures()
        extra_conf_str = 'TARGET_CFLAGS += "-DVERSAL_PLM=1"\n'
        self.GenLibxilFeatures('', extra_conf_str)

    def PsmMicroblaze(self):
        logger.info('Generating microblaze baremetal configuration for Versal PSM')
        self.MBTuneFeatures()
        extra_conf_str = 'TARGET_CFLAGS += "-DVERSAL_psm=1"\n'
        self.GenLibxilFeatures('', extra_conf_str)

    def AsuMicroblaze(self):
        logger.info('Generating microblaze baremetal configuration for %s ASU' % self.args.soc_family)
        self.MBRiscVTuneFeatures()
        # TARGET_CFLAGS need to be update
        extra_conf_str = ''
        self.GenLibxilFeatures('', extra_conf_str)

    def MBRiscVSetup(self):
        self.MBRiscVTuneFeatures()
        if self.os_hint.startswith('linux'):
            if not self.GenLinuxDts:
                self.MBRiscVLinux()
        elif self.os_hint.startswith('zephyr'):
            self.MBRiscVZephyr()

    def ArmCortexA9Setup(self):
        if self.os_hint.startswith('linux'):
            if not self.GenLinuxDts and not project_config.LinuxDisabledInYaml:
                self.CortexA9Linux()
        elif self.os_hint == 'fsbl':
            self.CortexA9Baremetal()
        elif self.os_hint.startswith('baremetal'):
            self.CortexA9Baremetal()
        elif self.os_hint.startswith('freertos'):
            self.CortexA9FreeRtos()
        else:
            logger.warning('cortex-a9 for unknown OS (%s), \
                    parsing Baremetal. %s' % (self.os_hint, self.domain))
            self.CortexA9Baremetal()

    def ArmCortexA53Setup(self):
        if self.os_hint.startswith('linux'):
            if not self.GenLinuxDts and not project_config.LinuxDisabledInYaml:
                self.CortexA53Linux()
        elif self.os_hint == 'fsbl':
            self.CortexA53Baremetal()
        elif self.os_hint.startswith('baremetal'):
            self.CortexA53Baremetal()
        elif self.os_hint.startswith('freertos'):
            self.CortexA53FreeRtos()
        elif self.os_hint.startswith('zephyr'):
            self.CortexZephyr()
        else:
            logger.warning('cortex-a53 for unknown OS (%s), \
                    parsing Baremetal. %s' % (self.os_hint, self.domain))
            self.CortexA53Baremetal()

    def ArmCortexA72Setup(self):
        if self.os_hint.startswith('linux'):
            if not self.GenLinuxDts and not project_config.LinuxDisabledInYaml:
                self.CortexA72Linux()
        elif self.os_hint.startswith('baremetal'):
            self.CortexA72Baremetal()
        elif self.os_hint.startswith('freertos'):
            self.CortexA72FreeRtos()
        elif self.os_hint.startswith('zephyr'):
            self.CortexZephyr()
        else:
            logger.warning('cortex-a72 for unknown OS (%s), \
                        parsing Baremetal. %s' % (self.os_hint, self.domain))
            self.CortexA72Baremetal()

    def ArmCortexA78Setup(self):
        if self.os_hint.startswith('linux'):
            if not self.GenLinuxDts and not project_config.LinuxDisabledInYaml:
                self.CortexA78Linux()
        elif self.os_hint.startswith('baremetal'):
            self.CortexA78Baremetal()
        elif self.os_hint.startswith('freertos'):
            self.CortexA78FreeRtos()
        elif self.os_hint.startswith('zephyr'):
            self.CortexZephyr()
        else:
            logger.warning('cortex-a78 for unknown OS (%s), \
                        parsing Baremetal. %s' % (self.os_hint, self.domain))
            self.CortexA78Baremetal()

    def ArmCortexR5Setup(self):
        if self.os_hint == 'fsbl':
            self.CortexR5Baremetal()
        elif self.os_hint.startswith('baremetal'):
            self.CortexR5Baremetal()
        elif self.os_hint.startswith('freertos'):
            self.CortexR5FreeRtos()
        elif self.os_hint.startswith('zephyr'):
            self.CortexZephyr()
        else:
            self.CortexR5Baremetal()

    def ArmCortexR52Setup(self):
        if self.os_hint.startswith('baremetal'):
            self.CortexR52Baremetal()
        elif self.os_hint.startswith('freertos'):
            self.CortexR52FreeRtos()
        elif self.os_hint.startswith('zephyr'):
            self.CortexZephyr()
        else:
            self.CortexR52Baremetal()

    def MicroblazeSetup(self):
        self.MBTuneFeatures()
        if self.os_hint == 'None' or self.os_hint.startswith('baremetal'):
            logger.warning(
                'Microblaze baremetal configuration is %s not yet implemented' % self.domain)
        elif self.os_hint == 'Linux':
            logger.warning(
                'Microblaze Linux configuration is %s not yet implemented' % self.domain)
        else:
            logger.warning('Microblaze for unknown OS (%s), not yet implemented. %s' % (
                self.os_hint, self.domain))

    def ParseCpuDict(self):
        if not self.MultiConfUser or not self.MultiConfMap:
            logger.debug("No multilibs enabled.")
            return

        for mc_name in self.MultiConfUser:
            if mc_name not in self.MultiConfMap:
                logger.error("Unable to find selected multiconfig (%s)" % mc_name)
            else:
                self.mcname = mc_name
                self.cpuname = self.MultiConfMap[mc_name]['cpuname']
                self.cpu = self.MultiConfMap[mc_name]['cpu']
                self.core = self.MultiConfMap[mc_name]['core']
                self.domain = self.MultiConfMap[mc_name]['domain']
                self.os_hint = self.MultiConfMap[mc_name]['os_hint']
                if self.cpu == 'arm,cortex-a9':
                    self.ArmCortexA9Setup()
                elif self.cpu == 'arm,cortex-a53':
                    self.ArmCortexA53Setup()
                elif self.cpu == 'arm,cortex-a72':
                    self.ArmCortexA72Setup()
                elif self.cpu == 'arm,cortex-a78':
                    self.ArmCortexA78Setup()
                elif self.cpu == 'arm,cortex-r5':
                    self.ArmCortexR5Setup()
                elif self.cpu == 'arm,cortex-r52':
                    self.ArmCortexR52Setup()
                elif self.cpu == 'xlnx,microblaze':
                    self.MicroblazeSetup()
                elif self.cpu == 'pmu-microblaze':
                    self.PmuMicroblaze()
                elif self.cpu == 'pmc-microblaze':
                    self.PmcMicroblaze()
                elif self.cpu == 'psm-microblaze':
                    self.PsmMicroblaze()
                elif self.cpu.startswith(('xlnx,microblaze-riscv', 'amd,mbv')):
                    self.MBRiscVSetup()
                elif self.cpu == 'xlnx,asu-microblaze_riscv':
                    self.AsuMicroblaze()
                else:
                    logger.warning('Unknown CPU %s' % self.cpu)

    def GenerateMultiConfigs(self):
        multiconfigs.GenerateMultiConfigFiles.GenerateMultiConfigs(self)

        self.ParseCpuDict()

        return self.MultiConfDict

    def __init__(self, args, multi_conf_map, system_conffile=''):
        multiconfigs.GenerateMultiConfigFiles.__init__(self, args, multi_conf_map, system_conffile=system_conffile)

        self.MBTunesDone = self.MBVTunesDone = self.GenLinuxDts = False

        if system_conffile:
            # Get the PL_DT_OVERLAY type from config
            self.args.gen_pl_overlay = common_utils.GetConfigValue(
                                        'CONFIG_SUBSYSTEM_PL_DT_OVERLAY_', system_conffile,
                                        'choice', '=y').lower().replace('_', '-')

def GetProcNameFromCpuInfo(cpuinfo_dict):
    for cpukey in cpuinfo_dict.keys():
        if re.findall('.*cortexa78.*|.*cortexa72.*|.*cortexa53.*|.*cortexa9.*|microblaze', cpukey):
            return cpukey


def CpuInfoToDict(cpu_info):
    cpu_info_dict = {}
    for _cpu in cpu_info.splitlines():
        if not _cpu.startswith('#') or _cpu.startswith('['):
            cpu, core, domain, cpu_name, os_hint = _cpu.split(' ', 4)
            # cpu_name is unique so using it as key
            cpu_info_dict[cpu_name] = {'cpu': cpu, 'core': core,
                                       'domain': domain, 'os_hint': os_hint}
    return cpu_info_dict


def GenSdtSystemHwFile(genmachine_scripts, Kconfig_syshw, proc_type, hw_file, output):
    logger.info('Generating Kconfig for the project')
    sdtipinfo_schema = os.path.join(
        genmachine_scripts, 'data', 'sdt_ipinfo.yaml')
    ipinfo_schema = sdtipinfo_schema
    syshw_file = os.path.join(output, 'sys_hw_data.yaml')

    lopper_utils.RunLopperSubcommand(output, output, hw_file,
                                     'petalinuxconfig_xlnx %s %s' % (proc_type,
                                                                     sdtipinfo_schema))
    logger.debug('Generating System HW file')
    kconfig_syshw.GenKconfigSysHW(syshw_file, ipinfo_schema, Kconfig_syshw)
    if not os.path.exists(Kconfig_syshw):
        raise Exception('Failed to Generate Kconfig_syshw File')


def ParseSDT(args):
    '''Check if vitis environment set and show the warning'''
    if 'XILINX_VITIS' in os.environ.keys():
        logger.warning('Vitis environment(XILINX_VITIS) found, '
                        'this may lead to failures. Recommended to start with new bash shell')

    def gatherHWInfo():
        hw_info = {}

        hw_info_cache = os.path.join(args.output, 'hw_info.yaml')
        # The lopper queries below are expensive and produce identical results
        # for an unchanged HW file, so reuse the previously gathered platform
        # info when the HW file has not changed.
        hw_file_changed = common_utils.FileChanged(
            args.output, 'HW_FILE', args.hw_file)
        if not hw_file_changed and os.path.exists(hw_info_cache):
            hw_info = yaml_utils.ReadYaml(hw_info_cache) or {}

        if not hw_info:
            logger.info('Getting Platform info from HW file')

            # Get machinefile name, device-id and model
            machine_info = lopper_utils.RunLopperUsingDomainFile(['lop-machine-name.dts'],
                                                                 args.work, args.output,
                                                                 args.hw_file, '')[0]
            local_machine_conf, hw_info['device_id'], hw_info['model'] = \
                machine_info.strip().split(' ', 2)
            hw_info['local_machine_conf'] = local_machine_conf

            # Generate CPU list
            cpu_info = lopper_utils.RunLopperUsingDomainFile(['lop-xilinx-id-cpus.dts'],
                                                             args.work, args.output,
                                                             args.hw_file, '')[0]
            hw_info['cpu_info_dict'] = CpuInfoToDict(cpu_info)

            # Get proc name
            hw_info['proc_type'] = GetProcNameFromCpuInfo(hw_info['cpu_info_dict'])

            # Cache the HW-derived info so an unchanged HW file can skip the
            # expensive lopper queries on subsequent runs.
            yaml_utils.WriteYaml(hw_info_cache, hw_info)

        # Apply user/CLI overrides on top of the HW-derived info. These are
        # cheap to (re)compute and may change independently of the HW file, so
        # they are intentionally not part of the cached data.
        if args.machine:
            logger.debug('Using the machine specified by user:%s' % args.machine)
            hw_info['machine'] = args.machine
        elif 'machine' not in hw_info:
            hw_info['machine'] = hw_info['local_machine_conf']

        if args.soc_family:
            logger.debug('Using the soc_family specified by user:%s' % args.soc_family)
            hw_info['soc_family'] = args.soc_family
        elif 'soc_family' not in hw_info:
            hw_info['soc_family'] = project_config.DetectSocFamily(
                                        hw_info['proc_type'], hw_info.get('device_id', ''))

        if args.soc_variant:
            logger.debug('Using the soc_variant specified by user:%s' % args.soc_variant)
            hw_info['soc_variant'] = args.soc_variant
        elif 'soc_variant' not in hw_info:
            hw_info['soc_variant'] = project_config.DetectSocVariant(hw_info['device_id'])

        # Generate Kconfig.syshw only when hw_file changes. GenSdtSystemHwFile
        # produces both Kconfig.syshw and sys_hw_data.yaml, so regenerate if
        # either output is missing (e.g. accidentally deleted by the user).
        if hw_file_changed or not os.path.exists(Kconfig_syshw) or \
                not os.path.exists(syshw_file):
            GenSdtSystemHwFile(genmachine_scripts, Kconfig_syshw,
                               hw_info['proc_type'], args.hw_file, args.output)

        return hw_info


    #### Setup:

    genmachine_scripts = project_config.GenMachineScriptsPath()

    project_cfgdir = os.path.join(args.output, 'configs')
    common_utils.CreateDir(project_cfgdir)

    # Scratch directory for lopper byproducts and transient DTS/DTSI/conf
    # files, kept under the output directory so it stays uncluttered.
    args.work = os.path.join(args.output, 'work')
    common_utils.CreateDir(args.work)

    Kconfig_syshw = os.path.join(project_cfgdir, 'Kconfig.syshw')
    Kconfig = os.path.join(project_cfgdir, 'Kconfig')
    syshw_file = os.path.join(args.output, 'sys_hw_data.yaml')
    system_conffile = os.path.join(args.output, 'config')

    config_dtsdir = os.path.join(args.config_dir, 'dts')

    # When --force is set, drop the cached change-detection hashes so every
    # tracked input is treated as changed and all configuration files are
    # regenerated from scratch.
    if getattr(args, 'force', False):
        logger.info('Force regeneration requested, ignoring cached hashes')
        common_utils.RemoveFile(os.path.join(args.output, '.statistics'))


    if not args.psu_init_path:
        args.psu_init_path = os.path.dirname(args.hw_file)
    else:
        logger.warning("Specifying the psu_init_path will result in a non-portable configuration.  For a portable configuration, adjust the ps init files within the SDT directory.")

    # Update PDI or bitstream path
    if not args.pl:
        args.pl = os.path.dirname(args.hw_file)


    #### Gather:
    hw_info = gatherHWInfo()

    if hw_info['machine']:
        args.machine = hw_info['machine']
    args.soc_family = hw_info['soc_family']
    args.soc_variant = hw_info['soc_variant']

    #### Generate Kconfig:
    project_config.GenKconfigProj(args, system_conffile, hw_info)

    # In case config file exists before prepocess use that
    cfg_machine = common_utils.GetConfigValue('CONFIG_YOCTO_MACHINE_NAME',
                                                    system_conffile)
    if cfg_machine:
        args.machine = cfg_machine

    project_config.PrintSystemConfiguration(args, hw_info['model'],
                            hw_info['device_id'], hw_info['cpu_info_dict'])

    # Update the sysconfig with command line arguments
    # to reflect in menuconfig/config
    project_config.PreProcessSysConf(args, system_conffile, hw_info)
    common_utils.RunMenuconfig(Kconfig, system_conffile,
                               args.menuconfig,
                               args.output, 'project')

    #### Process the configuration:
    post_process_config.PostProcessSysConf(
        args, system_conffile, syshw_file)

    # In case machine name updated in config
    cfg_machine = common_utils.GetConfigValue('CONFIG_YOCTO_MACHINE_NAME',
                                                     system_conffile)
    if cfg_machine:
        args.machine = cfg_machine

    # In case domain file provided in config
    domain_file_cfg = common_utils.GetConfigValue('CONFIG_YOCTO_MC_DOMAIN_FILEPATH',
                                                    system_conffile)
    args.domain_file = ''
    for _file in domain_file_cfg.split():
        _file = common_utils.ExpandFilePath(_file)
        args.domain_file += _file + ' '

    # In case dts_path updated in config
    cfg_dtspath = common_utils.GetConfigValue('CONFIG_SUBSYSTEM_DT_WORKSPACE',
                                                     system_conffile)
    if cfg_dtspath:
        args.dts_path = os.path.expandvars(cfg_dtspath)
    else:
        args.dts_path = args.machine

    if not os.path.isabs(args.dts_path):
        args.dts_path = os.path.join(config_dtsdir, args.dts_path)
    else:
        args.dts_path = os.path.realpath(args.dts_path)

    #### Generate the configuration:
    MCObject = sdtGenerateMultiConfigFiles(args, hw_info['multiconfigs'], system_conffile=system_conffile)

    project_config.GenerateConfiguration(args, hw_info,
                                         system_conffile,
                                         syshw_file,
                                         MCObject=MCObject)

def register_commands(subparsers):
    parser_sdt = subparsers.add_parser('parse-sdt',
                                       help='Parse System device-tree file and generate Yocto configurations.',
                                       usage='%(prog)s [--hw-description'
                                       ' <PATH_TO_SDTDIR>] [other options]'
                                       )
    parser_sdt.add_argument('-g', '--gen-pl-overlay', choices=['full', 'dfx'],
                            default=yaml_utils.AddYamlDefaultValues(['-g', '--gen-pl-overlay']),
                            help='Generate PL overlays for full or DFX configurations using\n'
                            'the xlnx_overlay_pl_dt lopper script.\n\n'
                            'Use this option only when PL is present in the design. Do\n'
                            'not use this option if the design does not include PL,\n'
                            'as no overlay is required.')
    parser_sdt.add_argument('-d', '--domain-file', metavar='<domain_file>',
                            default=yaml_utils.AddYamlDefaultValues(['-d', '--domain-file']),
                            action=common_utils.AppendArgWithSpace,
                            help='Path to domain file (.yaml) to use for generating the device tree.')
    parser_sdt.add_argument('-i', '--psu-init-path', metavar='<psu_init_path>',
                            default=yaml_utils.AddYamlDefaultValues(['-i', '--psu-init-path']),
                            help='Path to psu_init or ps7_init files, defaults to system device tree output directory',
                            type=os.path.realpath)
    parser_sdt.add_argument('-p', '--pl', metavar='<pl_path>',
                            default=yaml_utils.AddYamlDefaultValues(['-p', '--pl']),
                            help='Path to pdi or bitstream file', type=os.path.realpath)
    parser_sdt.add_argument('-l', '--localconf', metavar='<config_file>',
                            default=yaml_utils.AddYamlDefaultValues(['-l', '--localconf']),
                            help='Write local.conf changes to this file', type=os.path.realpath)
    parser_sdt.add_argument('--multiconfigfull', action='store_true',
                            default=yaml_utils.AddYamlDefaultValues('--multiconfigfull', False),
                            help='Generate/Enable Full set of multiconfig .conf and .dts files. Default is minimal.'
                                ' Search for CONFIG_YOCTO_BBMC prefix in --menuconfig to get the available multiconfig targets.')
    parser_sdt.add_argument('--dts-path', metavar='<dts_path>',
                            default=yaml_utils.AddYamlDefaultValues('--dts-path'),
                            help='Absolute path or subdirectory of conf/dts to place DTS files in (usually auto detected from DTS)')

    parser_sdt.set_defaults(func=ParseSDT)

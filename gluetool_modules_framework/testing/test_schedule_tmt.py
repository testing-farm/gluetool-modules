# Copyright Contributors to the Testing Farm project.
# SPDX-License-Identifier: Apache-2.0

import re
import os
import os.path
import shutil
import stat
import sys
import tempfile

import cattrs
import six

import gluetool
from gluetool import GlueError, GlueCommandError, Module
from gluetool.action import Action
from gluetool.log import Logging, format_blob, log_blob, log_dict
from gluetool.log import ContextAdapter, LoggingFunctionType  # Ignore PyUnusedCodeBear
from gluetool.utils import Command, dict_update, from_yaml, load_yaml, create_cattrs_unserializer, render_template

from gluetool_modules_framework.infrastructure.static_guest import StaticLocalhostGuest
from gluetool_modules_framework.libs import create_inspect_callback
from gluetool_modules_framework.libs.artifacts import artifacts_location
from gluetool_modules_framework.libs.guest_setup import GuestSetupStage
from gluetool_modules_framework.libs.sut_installation import INSTALL_COMMANDS_FILE
from gluetool_modules_framework.libs.testing_environment import TestingEnvironment, dict_nested_value
from gluetool_modules_framework.libs.test_schedule import TestSchedule, TestScheduleResult, TestScheduleEntryOutput, \
    TestScheduleEntryStage, TestScheduleEntryAdapter, TestScheduleEntryState, sanitize_name
from gluetool_modules_framework.libs.test_schedule import TestScheduleEntry as BaseTestScheduleEntry
from gluetool_modules_framework.libs.test_schedule_tmt import \
    DEFAULT_RESULT_LOG_MAX_SIZE, \
    DISCOVERED_TESTS_YAML, \
    PLAN_OUTCOME, PLAN_OUTCOME_WITH_ERROR, \
    RESULTS_YAML, RESULT_OUTCOME, RESULT_WEIGHT, \
    TMTDiscoveredTest, TMTExitCodes, TMTPlan, TMTResult, TestResult, TestArtifact, \
    TMT_ENV_FILE, TMT_LOG, TMT_REPRODUCER, TMT_VERBOSE_LOG, \
    detect_unsafe_ssh_options, normalize_ssh_directive, get_test_contacts, safe_name
from gluetool_modules_framework.testing_farm.testing_farm_request import TestingFarmRequest
from gluetool_modules_framework.libs.git import RemoteGitRepository
from gluetool_modules_framework.libs.pipeline_stages import (
    PIPELINE_INITIALIZATION_FINISHED, PIPELINE_TEST_DISCOVERY_STARTED
)
from gluetool_modules_framework.provision.artemis import ArtemisGuest

# Type annotations
from typing import cast, Any, Dict, FrozenSet, List, Optional, Tuple, Union, Set  # noqa

from gluetool_modules_framework.libs.results import TestSuite, Log, TestCase, TestCaseCheck, Guest, \
    TestCaseSubresult, Property, FmfId
from secret_type import Secret

CONTEXT_FILENAME_PREFIX = 'context-'
CONTEXT_FILENAME_SUFFIX = '.yaml'


class TestScheduleEntry(BaseTestScheduleEntry):
    @staticmethod
    def construct_id(tec: TestingEnvironment, plan: Optional[str] = None) -> str:

        entry_id = '{}:{}'.format(tec.compose, tec.arch)

        if plan is None:
            return entry_id

        return '{}:{}'.format(entry_id, plan)

    def __init__(
        self,
        logger: ContextAdapter,
        tec: TestingEnvironment,
        plan: str,
        repodir: str
    ) -> None:
        """
        Test schedule entry, suited for use with TMT runners.

        :param ContextAdapter logger: logger used as a parent of this entry's own logger.
        :param str plan: Name of the plan.
        """

        # As the ID use the test plan name
        super(TestScheduleEntry, self).__init__(
            logger,
            TestScheduleEntry.construct_id(tec, plan),
            'tmt'
        )

        self.testing_environment = tec
        self.testsuite_name = self.plan = plan
        self.results: Optional[List[TestResult]] = None
        self.repodir: str = repodir
        self.tmt_reproducer: List[str] = []
        self.tmt_reproducer_filepath: Optional[str] = None

        self.context_files: List[str] = []
        self.tmt_env_file: Optional[str] = None

    def log_entry(self, log_fn: Optional[LoggingFunctionType] = None) -> None:

        log_fn = log_fn or self.debug

        super(TestScheduleEntry, self).log_entry(log_fn=log_fn)

        log_fn('plan: {}'.format(self.plan))


def gather_plan_results(
    module: gluetool.Module,
    schedule_entry: TestScheduleEntry,
    work_dir: str,
    recognize_errors: bool = False,
    in_progress: bool = False
) -> Tuple[TestScheduleResult, List[TestResult]]:
    """
    Extracts plan results from tmt logs.

    :param module: The calling module.
    :param TestScheduleEntry schedule_entry: Plan schedule entry.
    :param str work_dir: Plan working directory.
    :param bool recognize_errors: If True, use PLAN_OUTCOME_WITH_ERROR for result mapping.
    :param bool in_progress: If True, tolerate missing/partial data (for use during test execution).
        When in_progress=True:
        - Missing results.yaml returns UNDEFINED instead of ERROR
        - Missing tests.yaml is allowed (contacts won't be available)
        - Invalid result outcomes are skipped instead of causing ERROR
    :returns: A tuple with overall_result and List[TestResult].
    """
    test_results: List[TestResult] = []
    discovered_tests: List[TMTDiscoveredTest] = []

    # TMT uses plan name as a relative directory to the working directory, but
    # plan start's with '/' character, strip it so we can use it with os.path.join
    plan_path = safe_name(schedule_entry.plan[1:])

    results_yaml = os.path.join(work_dir, plan_path, RESULTS_YAML)
    discovered_tests_yaml = os.path.join(work_dir, plan_path, DISCOVERED_TESTS_YAML)

    # Handle missing results.yaml
    if not os.path.exists(results_yaml):
        if in_progress:
            schedule_entry.debug("Results file '{}' not found yet during progress".format(results_yaml))
            return TestScheduleResult.UNDEFINED, test_results
        schedule_entry.warn("Could not find results file '{}' containing tmt results".format(results_yaml), sentry=True)
        return TestScheduleResult.ERROR, test_results

    # load test results from `results.yaml` which is created in tmt's execute step
    # https://tmt.readthedocs.io/en/latest/spec/steps.html#execute
    try:
        converter = gluetool.utils.create_cattrs_converter(prefer_attrib_converters=True)
        results = load_yaml(results_yaml, unserializer=gluetool.utils.create_cattrs_unserializer(List[TMTResult],
                                                                                                 converter=converter))
        log_dict(schedule_entry.debug, "loaded results from '{}'".format(results_yaml), results)

    except GlueError as error:
        if in_progress:
            schedule_entry.debug('Could not load results.yaml file during progress: {}'.format(error))
            return TestScheduleResult.UNDEFINED, test_results
        schedule_entry.warn('Could not load results.yaml file: {}'.format(error))
        return TestScheduleResult.ERROR, test_results
    except cattrs.errors.IterableValidationError as error:
        if in_progress:
            schedule_entry.debug('Could not load results.yaml file during progress: {}'.format(error))
            return TestScheduleResult.UNDEFINED, test_results
        raise gluetool.GlueError('Could not load results.yaml file: {}'.format(error))

    # Handle tests.yaml - required unless in_progress
    if not os.path.exists(discovered_tests_yaml):
        if not in_progress:
            schedule_entry.warn(
                "Could not find tests file '{}' containing discovered tests".format(discovered_tests_yaml),
                sentry=True)
            return TestScheduleResult.ERROR, test_results

        schedule_entry.debug("Tests file '{}' not found yet during progress".format(discovered_tests_yaml))

    else:
        # load test results from `tests.yaml` which is created in tmt's discover step
        # https://tmt.readthedocs.io/en/stable/spec/plans.html#discover
        try:
            converter = gluetool.utils.create_cattrs_converter(prefer_attrib_converters=True)
            discovered_tests = load_yaml(
                discovered_tests_yaml,
                unserializer=gluetool.utils.create_cattrs_unserializer(
                    List[TMTDiscoveredTest],
                    converter=converter,
                )
            )
            log_dict(schedule_entry.debug, "loaded tests from '{}'".format(discovered_tests_yaml), discovered_tests)

        except GlueError as error:
            if not in_progress:
                schedule_entry.warn('Could not load tests.yaml file: {}'.format(error))
                return TestScheduleResult.ERROR, test_results
            schedule_entry.debug('Could not load tests.yaml file during progress: {}'.format(error))
        except cattrs.errors.IterableValidationError as error:
            if not in_progress:
                raise gluetool.GlueError('Could not load tests.yaml file: {}'.format(error))
            schedule_entry.debug('Could not load tests.yaml file during progress: {}'.format(error))

    # Handle empty results
    if not results:
        if in_progress:
            return TestScheduleResult.UNDEFINED, test_results
        schedule_entry.warn('Could not find any results in results.yaml file')
        return TestScheduleResult.ERROR, test_results

    # iterate through all the test results and create TestResult for each
    for result in results:
        # translate result outcome
        try:
            outcome = RESULT_OUTCOME[result.result]
        except KeyError:
            if in_progress:
                schedule_entry.debug("Encountered invalid result '{}' during progress, skipping".format(result.result))
                continue
            schedule_entry.warn("Encountered invalid result '{}' in runner results".format(result.result))
            return TestScheduleResult.ERROR, test_results

        # copy the logs as we'll do some popping later
        logs: List[str] = result.log[:]

        # `artifacts_dir` is e.g. `work-sanitywft7y56u/testing-farm/sanity/execute`
        artifacts_dir = os.path.join(work_dir, plan_path, 'execute')
        artifacts: Set[TestArtifact] = set()

        # attach the artifacts directory itself, useful for browsing;
        # usually all artifacts are in the same dir
        if result.log:
            # `log_dir` is e.g. `data/guest/default-0/testing-farm/script-1`
            # NOTE: `logs[0]` might possibly be an unexpected directory when dealing with tests with custom results.
            # `logs[0]` is expected to be e.g. `data/guest/default-0/testing-farm/script-1/output.txt` but users are
            # free to influence this results entry.
            log_dir = os.path.normpath(os.path.join(artifacts_dir, os.path.dirname(logs[0])))
            artifacts.add(TestArtifact(
                name='log_dir',
                path=log_dir
            ))
            artifacts.add(TestArtifact(
                name='data',
                path=os.path.join(log_dir, 'data')
            ))

            # list all artifacts under 'data'
            data_path = os.path.join(log_dir, 'data')
            if os.path.exists(data_path):
                for dir, _, files in os.walk(data_path):
                    for file in files:
                        artifacts.add(TestArtifact(
                            name=os.path.join(dir, file).removeprefix(log_dir).lstrip('/'),
                            path=os.path.join(dir, file)
                        ))

            # the first log is the main one for developers, traditionally called "testout.log"
            testout = logs.pop(0)
            artifacts.add(TestArtifact(name='testout.log', path=os.path.join(artifacts_dir, testout)))

        # attach all other logs; name them after their filename; eventually, tmt results.yaml should
        # allow more meta-data, like declaring a HTML viewer
        for log in logs:
            artifacts.add(TestArtifact(name=os.path.basename(log), path=os.path.join(artifacts_dir, log)))

        checks = [
            TestCaseCheck(
                name=check.name,
                result=check.result,
                event=check.event,
                logs=[
                    Log(
                        href=artifacts_location(module, os.path.join(artifacts_dir, log), logger=schedule_entry.logger),
                        name=os.path.basename(log)
                    )
                    for log in check.log]
            ) for check in result.check
        ]

        subresults = [
            TestCaseSubresult(
                name=subresult.name,
                result=subresult.result,
                original_result=subresult.original_result,
                end_time=subresult.end_time,
                logs=[
                    Log(
                        href=artifacts_location(module, os.path.join(artifacts_dir, log), logger=schedule_entry.logger),
                        name=os.path.basename(log)
                    )
                    for log in subresult.log
                ]
            ) for subresult in result.subresult
        ]

        test_results.append(TestResult(
            name=result.name,
            result=outcome,
            artifacts=sorted(list(artifacts), key=lambda artifact: artifact.path),
            guest=result.guest,
            note=result.note,
            checks=checks,
            duration=result.duration,
            start_time=result.start_time,
            end_time=result.end_time,
            serial_number=result.serial_number,
            subresults=subresults,
            contacts=get_test_contacts(result.name, result.serial_number, discovered_tests),
            # NOTE: We check out into a branch named 'gluetool/<ref>', strip that prefix from results.
            fmf_id=FmfId(
                url=result.fmf_id.url,
                ref=result.fmf_id.ref.removeprefix('gluetool/') if result.fmf_id.ref else None,
                name=result.fmf_id.name,
                path=result.fmf_id.path,
            ) if result.fmf_id is not None else None,
            web_link=result.web_link,
        ))

    # If no results were processed, return UNDEFINED
    if not test_results:
        return TestScheduleResult.UNDEFINED, test_results

    # count the maximum result weight encountered, i.e. the overall result
    max_weight = max(RESULT_WEIGHT[result.result] for result in results)

    if recognize_errors:
        return PLAN_OUTCOME_WITH_ERROR[max_weight], test_results

    return PLAN_OUTCOME[max_weight], test_results


class TestScheduleTMT(Module):
    """
    Creates test schedule entries for ``test-scheduler`` module by inspecting FMF configuration using TMT tool.

        `<https://tmt.readthedocs.io>`

    It executes each plan in a separate schedule entry using ``tmt run``. For execution it uses ``how=connect``
    for the provision step.

    By default `tmt` errors are treated as test failures, use `--recognize-errors` option to treat them as errors.
    """

    name = 'test-schedule-tmt'
    description = 'Create test schedule entries for ``test-scheduler`` module by inspecting FMF configuration via TMT.'
    options = [
        ('TMT options', {
            'command': {
                'help': 'TMT command to use (default: %(default)s).',
                'default': 'tmt'
            },
            'plan-filter': {
                'help': """
                        Use the given filter passed to 'tmt plan ls --filter'. See pydoc fmf.filter for details.
                        (default: 'enabled:true').
                        """,
                'metavar': 'FILTER'
            },
            'test-filter': {
                'help': """
                        Use the given filter passed to 'tmt run discover plan test --filter'.
                        See pydoc fmf.filter for details. (default: none).
                        """,
                'metavar': 'FILTER'
            },
            'context-template-file': {
                'help': """
                        If specified, files are treated as templates for YAML mappings which, when rendered,
                        are passed to ``tmt`` via ``-c @foo`` option. (default: none)
                        """,
                'action': 'append',
                'default': []
            },
            'accepted-environment-variables': {
                'help': """
                        A comma delimited list of accepted environment variable names for the ``tmt`` process.
                        In case an environment a variable is provided, which does not match this list, the execution
                        is aborted.
                        """,
                'action': 'append',
                'default': []
            },
            'accepted-environment-secrets': {
                'help': """
                        A comma delimited list of accepted environment variable names for the ``tmt`` process.
                        In case an environment a variable is provided, which does not match this list, the execution
                        is aborted. These variables are intended for storing secrets and with the use of hide-secrets
                        module, they will be hidden in artifacts.
                        """,
                'action': 'append',
                'default': []
            },
            'environment-variables': {
                'help': """
                        A comma delimited list of additional environment variables and their values
                        for the ``tmt`` process.
                        """,
                'action': 'append',
                'default': [],
                'metavar': 'KEY1=VAL1,KEY2=VAL2'
            },
            'tmt-run-options': {
                'help': """
                        Additional options passed to ``tmt run``. Not added to the reproducer command
                        and to the ``tmt run discover`` command.
                        """,
                'action': 'append',
                'default': []
            },
            'tmt-environment-variables-map': {
                'help': """
                        Path to rules file for adding additional environment variables to tmt.
                        """
            },
            'unsafe-ssh-options': {
                'help': """
                        A comma delimited list of SSH option directives to refuse in plans and ``TMT_SSH_*``
                        environment variables.
                        """,
                'action': 'append',
                'metavar': 'DIRECTIVE1,DIRECTIVE2'
            }
        }),
        ('Result options', {
            'recognize-errors': {
                'help': 'If set, the error from tmt is recognized as test error.',
                'action': 'store_true',
            },
            'reproducer-comment': {
                'help': 'Comment added at the beginning of the tmt reproducer. (default: %(default)s).',
                'default': '# tmt reproducer'
            },
            'result-log-max-size': {
                'help': 'Maximum size of a result log read, in MiB. (default: %(default)s).',
                'default': DEFAULT_RESULT_LOG_MAX_SIZE,
                'type': int
            }
        }),
        ('Artemis options', {
            'artemis-command': {
                'help': 'Artemis command to use. (default: %(default)s).',
                'default': '/opt/artemis-cli/bin/artemis-cli',
            }
        })
    ]

    shared_functions = ['create_test_schedule', 'run_test_schedule_entry',
                        'serialize_test_schedule_entry_results', 'tmt_command',
                        'refresh_test_schedule_entry_results']

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super(TestScheduleTMT, self).__init__(*args, **kwargs)

    @gluetool.utils.cached_property
    def context_template_files(self) -> List[str]:

        return gluetool.utils.normalize_path_option(self.option('context-template-file'))

    @gluetool.utils.cached_property
    def accepted_environment_variables(self) -> List[str]:
        return gluetool.utils.normalize_multistring_option(self.option('accepted-environment-variables'))

    @gluetool.utils.cached_property
    def unsafe_ssh_options(self) -> FrozenSet[str]:
        # TFT-4839, see `detect_unsafe_ssh_options`.
        return frozenset(
            normalize_ssh_directive(directive)
            for directive in gluetool.utils.normalize_multistring_option(self.option('unsafe-ssh-options'))
        )

    @gluetool.utils.cached_property
    def accepted_environment_secrets(self) -> List[str]:
        return gluetool.utils.normalize_multistring_option(self.option('accepted-environment-secrets'))

    @gluetool.utils.cached_property
    def environment_variables(self) -> Dict[str, Any]:
        options = gluetool.utils.normalize_multistring_option(self.option('environment-variables'))

        if not options:
            return {}

        rendered_options = [
            gluetool.utils.render_template(option, **self.shared('eval_context'))
            for option in options
        ]

        return {
            keyval.split('=')[0]: keyval.split('=')[1]
            for keyval in rendered_options
        }

    @gluetool.utils.cached_property
    def test_filter(self) -> Optional[str]:
        if self.option('test-filter'):
            return str(self.option('test-filter'))

        tf_request = cast(Optional[TestingFarmRequest], self.shared('testing_farm_request'))
        if tf_request and tf_request.tmt and tf_request.tmt.test_filter:
            return tf_request.tmt.test_filter

        return None

    @gluetool.utils.cached_property
    def test_name(self) -> Optional[str]:
        tf_request = cast(Optional[TestingFarmRequest], self.shared('testing_farm_request'))
        if tf_request and tf_request.tmt and tf_request.tmt.test_name:
            return tf_request.tmt.test_name

        return None

    @gluetool.utils.cached_property
    def tmt_run_options(self) -> List[str]:
        return gluetool.utils.normalize_shell_option(self.option('tmt-run-options'))

    def _check_accepted_environment_variables(self, variables: Dict[str, str]) -> None:
        for key, _ in six.iteritems(variables):
            if key not in self.accepted_environment_variables + self.accepted_environment_secrets:
                raise GlueError(
                    "Environment variable '{}' is not allowed to be exposed to the tmt process".format(key)
                )

    def _base_tmt_process_environment(
        self,
        testing_environment: TestingEnvironment,
        extra_vars: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Build the base tmt process environment from deployment-level variables
        and request-level ``tmt.environment``.  Optional *extra_vars* are
        inserted between the two layers so that request-level variables
        always take precedence.
        """

        env = self.environment_variables.copy()

        if extra_vars:
            env.update(extra_vars)

        if testing_environment.tmt and testing_environment.tmt.get('environment'):
            self._check_accepted_environment_variables(testing_environment.tmt['environment'])
            env.update(testing_environment.tmt['environment'])

        return env

    @gluetool.utils.cached_property
    def environment_variables_map(self) -> Any:
        if not self.option('tmt-environment-variables-map'):
            return []

        return gluetool.utils.load_yaml(self.option('tmt-environment-variables-map'), logger=self.logger)

    def _context_templates(self, filepaths: List[str]) -> List[str]:

        templates = []

        for filepath in filepaths:
            try:
                with open(filepath, 'r') as f:
                    templates.append(f.read())

            except IOError as exc:
                raise gluetool.GlueError('Cannot open template file {}: {}'.format(filepath, exc))

        return templates

    def render_context_templates(
        self,
        logger: gluetool.log.ContextAdapter,
        context: Dict[str, Any],
        template_filepaths: Optional[List[str]] = None,
        filepath_dir: Optional[str] = None,
        filename_prefix: str = CONTEXT_FILENAME_PREFIX,
        filename_suffix: str = CONTEXT_FILENAME_SUFFIX
    ) -> List[str]:
        """
        Render context template files. For each template file, a file with rendered content is created.

        :param logger: logger to use for logging.
        :param dict context: context to use for rendering.
        :param str template_filepaths: list of paths to template files. If not set, paths set via
            ``--context-template-file`` option are used.
        :param str filepath_dir: all files are created in this directory. If not set, current working directory
            is used.
        :param str filename_prefix: all file names begin with this prefix.
        :param str filename_suffix: all file names end with this suffix.
        :returns: list of paths to rendered files, one for each template.
        """

        template_filepaths = template_filepaths or self.context_template_files
        filepath_dir = filepath_dir or os.getcwd()

        filepaths = []

        for template in self._context_templates(template_filepaths):
            with tempfile.NamedTemporaryFile(
                prefix=filename_prefix,
                suffix=filename_suffix,
                dir=filepath_dir,
                delete=False
            ) as f:
                f.write(
                    six.ensure_binary(gluetool.utils.render_template(template, logger=logger, **context))
                )

                f.flush()

            # Make the "temporary" file readable for investigation when pipeline's done.
            os.chmod(f.name, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)

            filepaths.append(f.name)

        return filepaths

    def _tmt_context_to_options(self, context: Dict[str, str]) -> List[str]:
        if not context:
            return []

        options: List[str] = []

        for name, value in six.iteritems(context):
            options += [
                '-c', '{}={}'.format(name, value)
            ]

        return options

    @gluetool.utils.cached_property
    def _root_option(self) -> List[str]:
        """
        Returns metadata ``--root PATH`` option for use in tmt commands. The path is fetched from Testing Farm request.
        """
        tf_request = cast(Optional[TestingFarmRequest], self.shared('testing_farm_request'))
        if tf_request and tf_request.tmt and tf_request.tmt.path:
            return ['--root', tf_request.tmt.path]
        return []

    def tmt_command(self, include_root: bool = True) -> List[str]:
        """
        Return the base tmt command.

        :param include_root: when set, the metadata ``--root PATH`` option (from ``test.fmf.path`` in the Testing Farm
            request) is appended. This is only correct for plan execution, which runs in the repository directory.
            Artifact installation (``prepare --how install``) runs in a different working directory where the relative
            metadata path does not exist, so it must set ``include_root=False``.
        """
        return [self.option('command')] + (self._root_option if include_root else [])

    def _prepare_tmt_env_file(self,
                              testing_environment_constraints: TestingEnvironment,
                              plan: str,
                              repodir: str,
                              work_dirpath: str) -> Optional[str]:
        # variables from testing-farm environment
        variables: Dict[str, Union[str, Secret[str]]] = {}

        if testing_environment_constraints.variables:
            variables.update(testing_environment_constraints.variables)

        eval_context = self.shared('eval_context')
        # variables from rules-engine's user variables, rendered with the evaluation context
        variables.update(self.shared('user_variables', logger=self.logger, context=eval_context) or {})

        # add secrets
        variables.update(testing_environment_constraints.secrets or {})

        if variables:
            # we MUST use a dedicated env file for each plan, to mitigate race conditions
            # plans are handled in threads ...
            tmt_env_file = TMT_ENV_FILE.format(plan[1:].replace('/', '-'))

            # The file the reproducer points at lives in the plan's work directory, because that is what ends up
            # in the pipeline artifacts. The repository clone is not archived, see TFT-5141.
            # TODO: teach `gluetool.utils.dump_yaml` how to work with `secret_type.Secret`
            gluetool.utils.dump_yaml(
                {k: (v._dangerous_extract() if isinstance(v, Secret) else v) for k, v in variables.items()},
                os.path.join(work_dirpath, tmt_env_file)
            )

            # tmt refuses environment files which lie outside of its metadata tree root, i.e. the repository clone,
            # so it has to consume a copy stored there.
            shutil.copy(os.path.join(work_dirpath, tmt_env_file), os.path.join(repodir, tmt_env_file))

            return tmt_env_file

        return None

    def _plans_from_git(self,
                        repodir: str,
                        context_files: List[str],
                        testing_environment: TestingEnvironment,
                        filter: Optional[str] = None) -> List[str]:
        """
        Return list of plans from given repository.

        :param str repodir: clone of a dist-git repository.
        :param str filter: use the given filter when listing plans.
        """

        command = [
            self.option('command')
        ]

        if context_files:
            command.extend([
                '--context=@{}'.format(filepath)
                for filepath in context_files
            ])

        tf_request = cast(Optional[TestingFarmRequest], self.shared('testing_farm_request'))

        command.extend(self._root_option)

        if testing_environment.tmt and 'context' in testing_environment.tmt:
            command.extend(self._tmt_context_to_options(testing_environment.tmt['context']))

        command.extend(['plan', 'ls'])

        if filter:
            command.extend(['--filter', filter])

        elif tf_request and tf_request.tmt and tf_request.tmt.plan_filter:
            command.extend(['--filter', tf_request.tmt.plan_filter])

        # by default we add enabled:true
        else:
            command.extend(['--filter', 'enabled:true'])

        if tf_request and tf_request.tmt and tf_request.tmt.plan:
            command.extend(['--', tf_request.tmt.plan])

        try:
            tmt_output = Command(command).run(
                cwd=repodir,
                env=self._base_tmt_process_environment(testing_environment) or None
            )

        except GlueCommandError as exc:
            # TODO: remove once tmt-1.21 is out
            # workaround until tmt prints errors properly to stderr
            log_blob(
                self.error,
                "Failed to get list of plans",
                exc.output.stderr or exc.output.stdout or '<no output>'
            )
            raise GlueError('Failed to list plans, TMT metadata are absent or corrupted.')

        if not tmt_output.stdout:
            raise GlueError("Did not find any plans. Command used '{}'.".format(' '.join(command)))

        output_lines = [line.strip() for line in tmt_output.stdout.splitlines()]

        # TMT emits warnings to stdout, spoiling the actual output, and we have to remove them before we consume
        # what's left. And it could be helpful to display them. When TMT gets wiser, we can remove this workaround.
        tmt_warnings = [line for line in output_lines if line.startswith('warning:')]

        plans = [line for line in output_lines if line not in tmt_warnings]

        if tmt_warnings:
            log_dict(self.warn, 'tmt emitted following warnings', tmt_warnings)

        log_dict(self.debug, 'tmt plans', plans)

        if not plans:
            raise GlueError('No plans found, cowardly refusing to continue.')

        return plans

    def _is_plan_empty(self,
                       plan: str,
                       tmt_env_file: Optional[str],
                       repodir: str,
                       context_files: List[str],
                       testing_environment: TestingEnvironment,
                       work_dirpath: str,
                       test_filter: Optional[str] = None,
                       test_name: Optional[str] = None,
                       tmt_id: Optional[str] = None) -> bool:
        """
        Return ``True`` if plan would have no tests after applying test selectors, otherwise return ``False``.
        """

        test_filter = test_filter or self.test_filter
        test_name = test_name or self.test_name

        command = [
            self.option('command')
        ]

        if context_files:
            command.extend([
                '--context=@{}'.format(filepath)
                for filepath in context_files
            ])

        command.extend(self._root_option)

        te_tmt = testing_environment.tmt

        if te_tmt and 'context' in te_tmt:
            command.extend(self._tmt_context_to_options(te_tmt['context']))

        command.append('run')

        if tmt_id:
            command.extend(['--id', tmt_id])

        if tmt_env_file:
            env_options = [
                '-e', '@{}'.format(tmt_env_file)
            ]
            command.extend(env_options)

        discover_extra_args = dict_nested_value(te_tmt, 'extra_args', 'discover')
        if discover_extra_args:
            for extra_args in discover_extra_args:
                command.extend(['discover'] + gluetool.utils.normalize_shell_option(extra_args))
        else:
            command.append('discover')

        command.extend(['plan', '--name', '^{}$'.format(plan)])

        if test_filter or test_name:
            command.extend(['test'])

        if test_filter:
            command.extend(['--filter', test_filter])

        if test_name:
            command.extend(['--name', test_name])

        try:
            tmt_output = Command(command).run(
                cwd=repodir,
                env=self._base_tmt_process_environment(testing_environment) or None
            )

        except GlueCommandError as exc:
            # It can happen that test discovery will report `No plans found`
            if exc.output.stderr and 'No plans found' in exc.output.stderr:
                return True

            log_blob(
                self.error,
                "Failed to discover tests",
                exc.output.stderr or exc.output.stdout or '<no output>'
            )
            raise GlueError('Failed to discover tests, TMT metadata are absent or corrupted.')

        self._save_output(tmt_output, os.path.join(work_dirpath, 'tmt-discover.log'))

        if not tmt_output.stderr:
            raise GlueError("Did not find any plans. Command used '{}'.".format(' '.join(command)))

        output_lines = [line.strip() for line in tmt_output.stderr.splitlines()]

        if any(['No tests found' in line for line in output_lines]):
            return True

        return False

    def export_plan(self,
                    repodir: str,
                    plan: str,
                    context_files: List[str],
                    tmt_env_file: Optional[str],
                    testing_environment: TestingEnvironment) -> Optional[TMTPlan]:
        command: List[str] = [self.option('command')]
        command.extend(self._root_option)
        command.extend(['--context=@{}'.format(filepath) for filepath in context_files])

        if testing_environment.tmt and 'context' in testing_environment.tmt:
            command.extend(self._tmt_context_to_options(testing_environment.tmt['context']))

        command.extend(['plan', 'export'])

        if tmt_env_file:
            env_options = [
                '-e', '@{}'.format(tmt_env_file)
            ]
            command.extend(env_options)

        command.extend(['^{}$'.format(re.escape(plan))])

        try:
            tmt_output = Command(command).run(
                cwd=repodir,
                env=self._base_tmt_process_environment(testing_environment) or None
            )

        except GlueCommandError as exc:
            # workaround until tmt prints errors properly to stderr
            log_dict(self.error, "Failed to get list of plans", {
                'command': ' '.join(command),
                'exception': exc.output.stderr
            })
            six.reraise(*sys.exc_info())

        output = tmt_output.stdout
        assert output

        try:
            self.info(output)
            exported_plans = from_yaml(output, unserializer=create_cattrs_unserializer(List[TMTPlan]))
            log_dict(self.debug, "loaded exported plan yaml", exported_plans)

        except GlueError as error:
            raise GlueError('Could not load exported plan yaml: {}'.format(error))

        if not exported_plans or len(exported_plans) != 1:
            self.warn('exported plan is not a single item, cowardly skipping extracting hardware')
            return None

        return exported_plans[0]

    def create_test_schedule(
        self,
        testing_environment_constraints: Optional[List[TestingEnvironment]] = None
    ) -> TestSchedule:
        """
        Create a test schedule based on list of tmt plans.

        :param list(gluetool_modules_framework.libs.testing_environment.TestingEnvironment)
            testing_environment_constraints:
                limitations put on us by the caller. In the form of testing environments - with some fields possibly
                left unspecified - the list specifies what environments are expected to be used for testing.
                At this moment, only ``arch`` property is obeyed.
        :returns: a test schedule consisting of :py:class:`TestScheduleEntry` instances.
        """

        if not testing_environment_constraints:
            self.warn('TMT scheduler does not support open constraints', sentry=True)
            return TestSchedule()

        self.shared('trigger_event', PIPELINE_INITIALIZATION_FINISHED)
        self.shared('trigger_event', PIPELINE_TEST_DISCOVERY_STARTED)

        self.require_shared('dist_git_repository')
        repository = cast(RemoteGitRepository, self.shared('dist_git_repository'))

        repodir = repository.clone(
            logger=self.logger,
            prefix=repository.clonedir_prefix
        )

        if self.has_shared('testing_farm_request'):
            self.info('fetching in-repository config')
            if repository.testing_farm_config and repository.remote_url:
                tf_request = cast(TestingFarmRequest, self.shared('testing_farm_request'))
                tf_request.modify_with_config(repository.testing_farm_config, repository.remote_url)

        root_logger: ContextAdapter = Logging.get_logger()

        schedule = TestSchedule()

        for tec in testing_environment_constraints:
            if tec.arch == tec.ANY:
                self.warn('TMT scheduler does not support open constraints', sentry=True)
                continue

            # Construct a custom logger for this particular TEC, to provide more context.
            # If we ever construct a schedule entry based on this TEC, such an entry would
            # construct the very similar logger, too.
            logger: ContextAdapter = TestScheduleEntryAdapter(root_logger, TestScheduleEntry.construct_id(tec))

            logger.info('looking for plans')

            # Prepare tmt context files
            context = gluetool.utils.dict_update(
                self.shared('eval_context'),
                {
                    'TEC': tec
                }
            )

            # The files the reproducer points at live in the current directory, because that is what ends up
            # in the pipeline artifacts. The repository clone is not archived, see TFT-5141.
            context_files: List[str] = []

            # tmt refuses context files which lie outside of its metadata tree root, i.e. the repository clone,
            # so it has to consume copies stored there. tmt runs in `repodir`, the file name is enough to find them.
            for context_filepath in self.render_context_templates(logger, context):
                context_file = os.path.basename(context_filepath)

                shutil.copy(context_filepath, os.path.join(repodir, context_file))

                context_files.append(context_file)

            plans = self._plans_from_git(repodir, context_files, tec, self.option('plan-filter'))

            for plan in plans:
                # Prepare environment for test schedule entry execution
                schedule_entry = TestScheduleEntry(root_logger, tec, plan, repodir)
                work_dirpath = self._prepare_environment(schedule_entry)
                schedule_entry.work_dirpath = work_dirpath

                tmt_env_file = self._prepare_tmt_env_file(tec, plan, repodir, work_dirpath)

                with tempfile.TemporaryDirectory() as tmpdir:
                    if self._is_plan_empty(
                        plan, tmt_env_file, repodir, context_files, tec, work_dirpath, tmt_id=tmpdir
                    ):
                        self.info("skipping empty plan '{}'".format(plan))
                        schedule_entry.stage = TestScheduleEntryStage.COMPLETE
                        schedule_entry.state = TestScheduleEntryState.OK
                        schedule_entry.result = TestScheduleResult.SKIPPED
                        schedule.append(schedule_entry)
                        continue

                # gather discovered tests in plan and report them into the results
                    _, test_results = gather_plan_results(
                        self, schedule_entry, tmpdir, self.option('recognize-errors'))
                schedule_entry.results = test_results

                exported_plan = self.export_plan(repodir, plan, context_files, tmt_env_file, tec)

                hardware = kickstart = watchdog_dispatch_delay = watchdog_period_delay = pool = None
                if exported_plan and exported_plan.provision:
                    # this module will never support multiple provision phases
                    if len(exported_plan.provision) > 1:
                        raise GlueError('Multiple provision phases not supported, refusing to continue.')

                    provision = exported_plan.provision[0]

                    # TFT-4839: refuse plans setting unsafe SSH options.
                    unsafe_ssh_options = detect_unsafe_ssh_options(
                        ssh_options=provision.ssh_option,
                        directives=self.unsafe_ssh_options
                    )
                    if unsafe_ssh_options:
                        raise GlueError(
                            'Refusing to run plan, unsafe SSH options are not allowed: {}'.format(
                                ', '.join(unsafe_ssh_options)
                            )
                        )

                    hardware = provision.hardware
                    kickstart = provision.kickstart
                    pool = provision.pool
                    watchdog_dispatch_delay = provision.watchdog_dispatch_delay
                    watchdog_period_delay = provision.watchdog_period_delay

                # Create `settings` dictionary if it doesn't exist and the watchdog specification exists in TMT plan
                if watchdog_dispatch_delay is not None or watchdog_period_delay is not None:
                    if tec.settings is None:
                        tec.settings = {}
                    # Watchdogs are part of the `provisioning` key
                    if 'provisioning' not in tec.settings:
                        tec.settings['provisioning'] = {}

                    # Assign the `watchdog-dispatch-delay` value from TMT plan if the value was not specified
                    # in the API request
                    if watchdog_dispatch_delay and tec.settings['provisioning'].get('watchdog_dispatch_delay') is None:
                        tec.settings['provisioning']['watchdog_dispatch_delay'] = watchdog_dispatch_delay

                    # Assign the `watchdog-period-delay` value from TMT plan if the value was not specified
                    # in the API request
                    if watchdog_period_delay and tec.settings['provisioning'].get('watchdog_period_delay') is None:
                        tec.settings['provisioning']['watchdog_period_delay'] = watchdog_period_delay

                schedule_entry.testing_environment = TestingEnvironment(
                    arch=tec.arch,
                    compose=tec.compose,
                    snapshots=tec.snapshots,
                    pool=tec.pool or pool,
                    variables=tec.variables,
                    secrets=tec.secrets,
                    artifacts=tec.artifacts,
                    hardware=tec.hardware or hardware,
                    kickstart=tec.kickstart or kickstart,
                    settings=tec.settings,
                    tmt=tec.tmt,
                    excluded_packages=exported_plan.excludes(logger=self.logger) if exported_plan else []
                )

                schedule_entry.tmt_reproducer.extend(repository.commands)

                schedule_entry.context_files = context_files
                schedule_entry.tmt_env_file = tmt_env_file

                schedule.append(schedule_entry)

        schedule.log(self.debug, label='complete schedule')

        return schedule

    def _prepare_environment(self, schedule_entry: TestScheduleEntry) -> str:
        """
        Prepare local environment for running the schedule entry, by setting up some directories and files.

        :returns: a path to a work directory, dedicated for this entry.
        """

        # Create a working directory, we try hard to keep all the related work inside this directory.
        # This directory is passed to `tmt run --id` and tmt will keep all test artifacts.
        # Sanitize the plan name, tmt passes the directory to `podman -v`, which cannot handle `:` in paths.
        # Workaround for https://github.com/teemtee/tmt/issues/4891

        work_dir_prefix = 'work-{}'.format(safe_name(os.path.basename(schedule_entry.plan)))

        # tempfile.mkdtemp returns an absolute path to the directory, but the unspoken convention says
        # we must use paths that are relative to the current working directory. Therefore we must make
        # both schedule entry's work dir relative to the CWD.
        work_dir = os.path.relpath(
            tempfile.mkdtemp(dir=os.getcwd(), prefix=work_dir_prefix),
            os.getcwd()
        )

        # Make sure it's possible to enter our directories for other parties. We're not that concerned with privacy,
        # we'd rather let common users inside the directories when inspecting the pipeline artifacts. Therefore
        # setting their permissions to ug=rwx,o=rx.

        os.chmod(
            work_dir,
            stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IWGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH  # noqa: E501  # line too long
        )

        schedule_entry.info("working directory '{}'".format(work_dir))

        return work_dir

    def _save_output(self, output: gluetool.utils.ProcessOutput, filepath: str) -> None:
        with open(filepath, 'w') as f:
            def _write(label: str, s: str) -> None:
                f.write('{}\n{}\n\n'.format(label, s))

            _write('# STDOUT:', format_blob(cast(str, output.stdout)))
            _write('# STDERR:', format_blob(cast(str, output.stderr)))

            f.flush()

    def _run_plan(self,
                  schedule_entry: TestScheduleEntry,
                  work_dirpath: str,
                  tmt_log_filepath: str) -> Tuple[TestScheduleResult, List[TestResult]]:
        """
        Run a test plan, observe and report results.
        """

        # We're going to spawn new thread for `_run_plan`, therefore we will have to setup its thread
        # root action to the current one of this thread.
        current_action = Action.current_action()

        assert schedule_entry.guest is not None

        Action.set_thread_root(current_action)

        dict_update(
            self.shared('eval_context'),
            {
                'GUEST': schedule_entry.guest
            }
        )

        self.info('running in {}'.format(schedule_entry.repodir))

        # download all guest setup commands in the reproducer
        guest_setups = []
        for i, output in enumerate(schedule_entry.guest_setup_outputs.get(GuestSetupStage.ARTIFACT_INSTALLATION, [])):
            commands = os.path.join(output.log_path, INSTALL_COMMANDS_FILE)
            if os.path.exists(commands):
                local_file = 'guest-setup-{}.sh'.format(i)
                schedule_entry.tmt_reproducer.append(
                    'curl -o {} -L {}'.format(local_file, artifacts_location(self, commands, logger=self.logger))
                )
                guest_setups.append(local_file)
            else:
                self.debug(
                    'ARTIFACT_INSTALLATION output {} did not create a {}'.format(output, INSTALL_COMMANDS_FILE))

        # work_dirpath is relative to the current directory, but tmt expects it to be a absolute path
        # so it recognizes it as a path instead of run directory name
        command: List[str] = [
            self.option('command')
        ]

        command.extend(self._root_option)

        # create guest setup reproducer command, this needs to include `--root`, `--context` is not needed
        # used later when constructing the reproducer commands
        guest_setup_reproducer = []
        if guest_setups:
            for guest_setup in guest_setups:
                joined_command = ' '.join(command)
                guest_setup_reproducer.append('{} run --last login < {}'.format(joined_command, guest_setup))
                # and finally run the test plan
                guest_setup_reproducer.append('{} run --last --since prepare'.format(joined_command))

        # add context from options
        for context_file in schedule_entry.context_files:
            command.append('--context=@{}'.format(context_file))

            # reproducer command to download the context file, rendered in the current directory under the same name
            schedule_entry.tmt_reproducer.append(
                'curl -LO {}'.format(artifacts_location(self, context_file, logger=self.logger))
            )

        assert schedule_entry.testing_environment

        # add context from request
        if schedule_entry.testing_environment.tmt and 'context' in schedule_entry.testing_environment.tmt:
            tmt_context = self._tmt_context_to_options(schedule_entry.testing_environment.tmt['context'])
            command.extend(tmt_context)

        # reproducer is the command which we present to user for reproducing the execution
        # on their localhost
        reproducer = command.copy()

        reproducer.extend([
            'run',
            '--until provision' if guest_setups else '--all',
            '--verbose'
        ])

        command.extend([
            '--allow-unsafe-behavior=provision/connect.reboot-commands',
            'run',
            '--all',
            '--verbose',
            '--id', os.path.abspath(work_dirpath)
        ])

        command.extend(self.tmt_run_options)

        # update eval context with guest name
        dict_update(
            self.shared('eval_context'),
            {
                'GUEST': schedule_entry.guest
            }
        )

        if schedule_entry.tmt_env_file:
            env_options = [
                '-e', '@{}'.format(schedule_entry.tmt_env_file)
            ]
            command.extend(env_options)
            reproducer.extend(env_options)

            # reproducer command to download the environment file
            schedule_entry.tmt_reproducer.append(
                'curl -LO {}'.format(
                    artifacts_location(
                        self,
                        os.path.relpath(os.path.join(work_dirpath, schedule_entry.tmt_env_file)),
                        logger=self.logger)
                )
            )

        # `discover` step in case of extra arguments
        discover_extra_args = dict_nested_value(schedule_entry.testing_environment.tmt, 'extra_args', 'discover')
        if discover_extra_args:
            for extra_args in discover_extra_args:
                command.extend(['discover'] + gluetool.utils.normalize_shell_option(extra_args))
                reproducer.extend(['discover'] + gluetool.utils.normalize_shell_option(extra_args))

        # `prepare` step in case of extra arguments
        prepare_extra_args = dict_nested_value(schedule_entry.testing_environment.tmt, 'extra_args', 'prepare')
        if prepare_extra_args:
            for extra_args in prepare_extra_args:
                command.extend(['prepare'] + gluetool.utils.normalize_shell_option(extra_args))
                reproducer.extend(['prepare'] + gluetool.utils.normalize_shell_option(extra_args))

        if isinstance(schedule_entry.guest, StaticLocalhostGuest):
            local_command = [
                # `provision` step for container based execution
                'provision',
                '--how', 'container'
            ]
            command += local_command
            reproducer += local_command

        else:
            # `provision` step for Artemis based execution
            assert schedule_entry.guest.environment is not None
            assert isinstance(schedule_entry.guest.environment.compose, str)
            reproducer.extend([
                'provision',
                '--how', 'virtual',
                '--image', schedule_entry.guest.environment.compose,
            ])

            assert schedule_entry.guest.key is not None
            assert schedule_entry.guest.hostname is not None

            assert isinstance(schedule_entry.guest, ArtemisGuest)

            reboot_command = " ".join([
                self.option('artemis-command'),
                'guest',
                'reboot',
                schedule_entry.guest.artemis_id
            ])

            command.extend([
                'provision',
                '--how', 'connect',
                '--guest', schedule_entry.guest.hostname,
                '--key', schedule_entry.guest.key,
                '--port', str(schedule_entry.guest.port),
                '--soft-reboot', '',
                '--systemd-soft-reboot', '',
                '--hard-reboot', reboot_command,
            ])

        # `report` step in case of extra arguments
        report_extra_args = dict_nested_value(schedule_entry.testing_environment.tmt, 'extra_args', 'report')
        if report_extra_args:
            for extra_args in report_extra_args:
                command.extend(['report'] + gluetool.utils.normalize_shell_option(extra_args))
                reproducer.extend(['report'] + gluetool.utils.normalize_shell_option(extra_args))

        # `finish` step in case of extra arguments
        finish_extra_args = dict_nested_value(schedule_entry.testing_environment.tmt, 'extra_args', 'finish')
        if finish_extra_args:
            for extra_args in finish_extra_args:
                command.extend(['finish'] + gluetool.utils.normalize_shell_option(extra_args))
                reproducer.extend(['finish'] + gluetool.utils.normalize_shell_option(extra_args))

        # `plan` step
        command.extend([
            'plan',
            '--name', r'^{}$'.format(re.escape(schedule_entry.plan))
        ])
        reproducer.extend([
            'plan',
            '--name', r'^{}$'.format(re.escape(schedule_entry.plan))
        ])

        if self.test_filter or self.test_name:
            tests_selector = ['tests']
            if self.test_filter:
                tests_selector.extend(['--filter', self.test_filter])
            if self.test_name:
                tests_selector.extend(['--name', self.test_name])

            command.extend(tests_selector)
            reproducer.extend(tests_selector)

        def _sanitize_environment_variables(variables: Dict[str, str]) -> str:
            return ' '.join(["{}=hidden".format(key) for key, _ in six.iteritems(variables)])

        te_tmt = schedule_entry.testing_environment.tmt

        # compute map-based environment variables first
        environment_variables_from_map = {}
        if te_tmt and 'environment' in te_tmt and te_tmt['environment']:
            environment_variables_map_context = {
                **te_tmt['environment'],
                'COLDSTORE_URL': self.shared('coldstore_url'),
                'schedule_entry': schedule_entry,
            }
            for instr in self.environment_variables_map:
                if not self.shared(
                    'evaluate_rules',
                    instr.get('rule', 'True'),
                    context=environment_variables_map_context
                ):
                    continue

                if 'environment' not in instr:
                    self.warn('Rules matched but did not yield any environment variables', sentry=True)
                    continue

                environment_variables_from_map = {
                    k: render_template(v, **environment_variables_map_context) for k, v in instr['environment'].items()
                }
                break

        # layering: deployment < map < request (request always wins)
        tmt_process_environment = self._base_tmt_process_environment(
            schedule_entry.testing_environment,
            extra_vars=environment_variables_from_map or None
        )

        if te_tmt and 'environment' in te_tmt and te_tmt['environment']:
            schedule_entry.tmt_reproducer.append(
                'export {}'.format(
                    _sanitize_environment_variables(te_tmt['environment'])
                )
            )

            if self.has_shared('add_secrets'):
                self.shared('add_secrets', [
                    value for key, value in te_tmt['environment'].items()
                    if value and key in self.accepted_environment_secrets
                ])

            if self.has_shared('check_create_rp_launch'):
                launch_id = self.shared('check_create_rp_launch', schedule_entry)
                if launch_id:
                    tmt_process_environment['TMT_PLUGIN_REPORT_REPORTPORTAL_UPLOAD_TO_LAUNCH'] = launch_id

        # TFT-4839: refuse `TMT_SSH_*` variables mapping to unsafe SSH options (defense in depth).
        unsafe_ssh_options = detect_unsafe_ssh_options(
            environment=tmt_process_environment,
            directives=self.unsafe_ssh_options
        )
        if unsafe_ssh_options:
            raise GlueError(
                'Refusing to run plan, unsafe SSH options are not allowed: {}'.format(
                    ', '.join(unsafe_ssh_options)
                )
            )

        # add tmt reproducer suitable for local execution: run until provisioning
        schedule_entry.tmt_reproducer.append(' '.join(reproducer))

        # now run all guest setups in the local reproducer; if we don't have any, then we already did `run --all` above
        # the reproducer was constructed earlier, as it needs to include `--root` if test.tmt.path specified in the API
        if guest_setups:
            schedule_entry.tmt_reproducer.extend(guest_setup_reproducer)

        def _save_reproducer(reproducer: str) -> None:

            assert schedule_entry.tmt_reproducer_filepath
            with open(schedule_entry.tmt_reproducer_filepath, 'w') as f:
                def _write(*args: Any) -> None:
                    f.write('\n'.join(args))

                # TODO: artifacts instalation should be added once new plugin is ready
                _write(
                    self.option('reproducer-comment'),
                    reproducer
                )

                f.flush()

        tmt_output = None

        # run plan via tmt, note that the plan MUST be run in the artifact_dirpath
        try:
            tmt_output = Command(command).run(
                cwd=schedule_entry.repodir,
                inspect=True,
                inspect_callback=create_inspect_callback(schedule_entry.logger),
                env=tmt_process_environment or None
            )

        except GlueCommandError as exc:
            tmt_output = exc.output

        finally:
            if tmt_output:
                self._save_output(tmt_output, tmt_log_filepath)
            if schedule_entry.tmt_reproducer:
                _save_reproducer('\n'.join(schedule_entry.tmt_reproducer))

        self.info('tmt exited with code {}'.format(tmt_output.exit_code))

        # check if tmt failed to produce results
        if tmt_output.exit_code == TMTExitCodes.RESULTS_MISSING:
            schedule_entry.warn('tmt did not produce results, skipping results evaluation')

            return TestScheduleResult.FAILED, [
                TestResult(
                    name=schedule_entry.id,
                    result=RESULT_OUTCOME['fail'],
                    artifacts=[
                        TestArtifact(name='testout.log', path=tmt_log_filepath),
                        TestArtifact(name='log_dir', path=os.path.split(tmt_log_filepath)[0]),
                    ],
                    checks=[],
                    subresults=[],
                )
            ]

        # gather overall plan run result and test results
        plan_results, test_results = gather_plan_results(
            self, schedule_entry, work_dirpath, self.option('recognize-errors'))

        # check if tmt exited with an error and show it on the plan level
        if tmt_output.exit_code == TMTExitCodes.TESTS_ERROR:
            schedule_entry.warn('tmt exited with an error, plan results are overwritten to show the error')
            plan_results = TestScheduleResult.ERROR

        return plan_results, test_results

    def run_test_schedule_entry(self, schedule_entry: TestScheduleEntry) -> None:

        # this schedule entry is not ours, move it along
        if schedule_entry.runner_capability != 'tmt':
            self.overloaded_shared('run_test_schedule_entry', schedule_entry)
            return

        self.shared('trigger_event', 'test-schedule-runner-sti.schedule-entry.started',
                    schedule_entry=schedule_entry)

        # schedile_entry.work_dirpath is created during test schedule creation, see 'create_test_schedule' function
        assert schedule_entry.work_dirpath

        tmt_log_filepath = os.path.join(schedule_entry.work_dirpath, TMT_LOG)
        schedule_entry.tmt_reproducer_filepath = os.path.join(schedule_entry.work_dirpath, TMT_REPRODUCER)

        artifacts = artifacts_location(self, tmt_log_filepath, logger=schedule_entry.logger)

        schedule_entry.info('TMT logs are in {}'.format(artifacts))

        plan_result, test_results = self._run_plan(schedule_entry, schedule_entry.work_dirpath, tmt_log_filepath)

        schedule_entry.result = plan_result
        schedule_entry.results = test_results

        log_dict(schedule_entry.debug, 'results', test_results)

        self.shared('trigger_event', 'test-schedule-runner-sti.schedule-entry.finished',
                    schedule_entry=schedule_entry)

    def serialize_test_schedule_entry_results(self, schedule_entry: TestScheduleEntry, test_suite: TestSuite) -> None:

        if schedule_entry.runner_capability != 'tmt':
            self.overloaded_shared('serialize_test_schedule_entry_results', schedule_entry, test_suite)
            return

        if schedule_entry.work_dirpath:
            # When a test suite is skipped, it is most likely due to not finding any tests in discover step. Adding
            # discover log to results.
            if schedule_entry.result == TestScheduleResult.SKIPPED:
                tmt_discover_log_href = artifacts_location(
                    self,
                    os.path.join(schedule_entry.work_dirpath, 'tmt-discover.log'),
                    logger=schedule_entry.logger
                )
                log_to_add = Log(href=tmt_discover_log_href, name='tmt-discover-log')
                if log_to_add not in test_suite.logs:
                    test_suite.logs.append(log_to_add)

            workdir_href = artifacts_location(self, schedule_entry.work_dirpath, logger=schedule_entry.logger)
            log_to_add = Log(href=workdir_href, name='workdir')
            if log_to_add not in test_suite.logs:
                test_suite.logs.append(log_to_add)

            tmt_log_filepath = os.path.join(schedule_entry.work_dirpath, TMT_LOG)
            if os.path.exists(tmt_log_filepath):
                tmt_log_href = artifacts_location(self, tmt_log_filepath, logger=schedule_entry.logger)
                log_to_add = Log(href=tmt_log_href, name='tmt-log')
                if log_to_add not in test_suite.logs:
                    test_suite.logs.append(log_to_add)

                # If the plan errored (tmt ran to completion but reported an error), point the plan-level error
                # to the tmt log so the user lands on it directly. Only set it if a more specific log (e.g. a
                # failing guest-setup phase) has not been linked already. The verbose log stays in the logs list.
                if schedule_entry.result == TestScheduleResult.ERROR and test_suite.error_log_href is None:
                    test_suite.error_log_name = log_to_add.name
                    test_suite.error_log_href = tmt_log_href

            tmt_verbose_log_filepath = os.path.join(schedule_entry.work_dirpath, TMT_VERBOSE_LOG)
            if os.path.exists(tmt_verbose_log_filepath):
                tmt_verbose_log_href = artifacts_location(self, tmt_verbose_log_filepath, logger=schedule_entry.logger)
                log_to_add = Log(href=tmt_verbose_log_href, name='tmt-verbose-log')
                if log_to_add not in test_suite.logs:
                    test_suite.logs.append(log_to_add)

            data_filepath = os.path.join(schedule_entry.work_dirpath, safe_name(schedule_entry.plan[1:]), 'data')
            if os.path.exists(data_filepath):
                log_to_add = Log(
                    href=artifacts_location(self, data_filepath, logger=schedule_entry.logger),
                    name='data'
                )
                if log_to_add not in test_suite.logs:
                    test_suite.logs.append(log_to_add)

            if isinstance(schedule_entry.guest, ArtemisGuest) and schedule_entry.guest.guest_logs:
                for log in schedule_entry.guest.guest_logs:
                    if not log.save_empty and log.content is None:
                        continue

                    log_filepath = os.path.join(
                        schedule_entry.work_dirpath, log.filename.format(guestname=schedule_entry.guest.artemis_id)
                    )
                    log_href = artifacts_location(self, log_filepath)
                    log_to_add = Log(href=log_href, name=log.name)
                    if log_to_add not in test_suite.logs:
                        test_suite.logs.append(log_to_add)

        if schedule_entry.tmt_reproducer_filepath:
            href = artifacts_location(self, schedule_entry.tmt_reproducer_filepath, logger=schedule_entry.logger)
            log_to_add = Log(href=href, name='tmt-reproducer')
            if log_to_add not in test_suite.logs:
                test_suite.logs.append(log_to_add)

        if test_suite.requested_environment is None:
            test_suite.requested_environment = schedule_entry.testing_environment

        if schedule_entry.guest is not None and test_suite.guest_environment is None:
            test_suite.guest_environment = schedule_entry.guest.environment

        if test_suite.provisioned_environment is None:
            if schedule_entry.provisioned_environment is not None:
                test_suite.provisioned_environment = schedule_entry.provisioned_environment
            elif schedule_entry.guest is not None and schedule_entry.guest.environment is not None:
                guest_env = schedule_entry.guest.environment
                test_suite.provisioned_environment = TestingEnvironment(
                    compose=self.shared('actual_compose', guest_env.compose)
                    if self.has_shared('actual_compose') else guest_env.compose,
                    arch=guest_env.arch,
                    snapshots=guest_env.snapshots
                )

        if not schedule_entry.results:
            return

        for task in schedule_entry.results:
            # artifacts
            test_case = TestCase(
                name=task.name,
                result=task.result,
                subresults=task.subresults,
                note=task.note,
                checks=task.checks,
                duration=task.duration,
                start_time=task.start_time,
                end_time=task.end_time,
                guest=Guest(name=task.guest.name) if task.guest else None,
                serial_number=task.serial_number,
                fmf_id=task.fmf_id,
            )

            if task.result == 'failed':
                test_case.failure = True

            if task.result == 'error':
                test_case.error = True

            if schedule_entry.guest is not None:
                # test properties
                assert schedule_entry.guest.environment is not None
                assert schedule_entry.guest.hostname is not None

                test_case.properties.extend([
                    Property('baseosci.arch', str(schedule_entry.guest.environment.arch)),
                    Property('baseosci.connectable_host', schedule_entry.guest.hostname),
                    Property('baseosci.guest-compose', str(schedule_entry.guest.environment.compose)),
                    Property('baseosci.status', schedule_entry.stage.value.capitalize()),
                    Property('baseosci.testcase.source.url', self.shared('dist_git_repository').web_url or ''),
                    Property('baseosci.variant', ''),
                ])

                if schedule_entry.testing_environment is not None:
                    test_case.properties.append(
                        Property('baseosci.requested-compose', str(schedule_entry.testing_environment.compose))
                    )

                if schedule_entry.provisioned_environment is not None:
                    test_case.properties.append(
                        Property('baseosci.provisioned-compose', str(schedule_entry.provisioned_environment.compose))
                    )

                if schedule_entry.work_dirpath:
                    test_case.properties.append(
                        Property('id', '{}_{}_{}_{}'.format(
                            schedule_entry.work_dirpath,
                            sanitize_name(test_suite.name, allow_slash=False),
                            test_case.serial_number,
                            test_case.guest.name if test_case.guest else None
                        ))
                    )

            test_case.properties.append(
                Property('web-link', task.web_link or '')
            )

            if len(task.contacts) > 0:
                test_case.properties.extend([
                    Property('contact', contact) for contact in task.contacts
                ])

            for artifact in task.artifacts:
                path = artifacts_location(self, artifact.path, logger=schedule_entry.logger)

                output = TestScheduleEntryOutput(
                        stage=TestScheduleEntryStage.RUNNING,
                        label=artifact.name,
                        log_path=path,
                        additional_data=None
                    )
                if output not in schedule_entry.outputs:
                    schedule_entry.outputs.append(output)

                log_to_add = Log(
                    href=path,
                    name=artifact.name,
                    schedule_stage='running',
                    schedule_entry=schedule_entry.id
                )
                if log_to_add not in test_case.logs:
                    test_case.logs.append(log_to_add)

                # Add test output to system_out, used only for "native" xunit
                # Process only 'testout.log' (output.txt) which contains reasonable human output
                if os.path.isfile(artifact.path) and artifact.name == 'testout.log':
                    # test output can contain invalid utf characters, make sure to replace them
                    with open(artifact.path, 'r', errors='replace') as f:
                        log_size = os.path.getsize(artifact.path)
                        max_log_size = self.option('result-log-max-size') * 1024 * 1024

                        # TFT-3175
                        # The output can be very large and reading it whole can easily lead to OOM.
                        # Send to Sentry to see how many pipelines are affected by this.
                        if log_size > max_log_size:
                            self.warn(
                                "Artifact '{}' is too large - {} bytes, limiting output to {} bytes".format(
                                    artifact.path, log_size, max_log_size
                                ),
                                sentry=True
                            )
                            f.seek(log_size - max_log_size)

                            test_case.system_out.append(
                                "Output too large, limiting output to last {} MiB.\n\n".format(
                                    self.option('result-log-max-size')
                                )
                                + f.read()
                            )
                        else:
                            test_case.system_out.append(f.read())

            assert schedule_entry.testing_environment is not None
            test_case.requested_environment = schedule_entry.testing_environment
            if schedule_entry.guest is not None:
                test_case.guest_environment = schedule_entry.guest.environment
            if schedule_entry.provisioned_environment is not None:
                test_case.provisioned_environment = schedule_entry.provisioned_environment
            elif schedule_entry.guest is not None and schedule_entry.guest.environment is not None:
                guest_env = schedule_entry.guest.environment
                test_case.provisioned_environment = TestingEnvironment(
                    compose=self.shared('actual_compose', guest_env.compose)
                    if self.has_shared('actual_compose') else guest_env.compose,
                    arch=guest_env.arch,
                    snapshots=guest_env.snapshots
                )

            if test_case not in test_suite.test_cases:
                test_suite.test_cases.append(test_case)

    def refresh_test_schedule_entry_results(self, schedule_entry: TestScheduleEntry) -> None:
        """
        Refresh schedule entry results from results.yaml during progress.

        This allows partial results to be shown while tests are still running.
        Called before generating results.xml during progress archiving.

        :param schedule_entry: The schedule entry to refresh results for.
        """
        # This schedule entry is not ours, pass it along
        if schedule_entry.runner_capability != 'tmt':
            self.overloaded_shared('refresh_test_schedule_entry_results', schedule_entry)
            return

        # Only refresh for running entries that have a work directory
        if not schedule_entry.work_dirpath:
            return

        if schedule_entry.stage != TestScheduleEntryStage.RUNNING:
            return

        # Use gather_plan_results with in_progress=True to handle partial results
        _, test_results = gather_plan_results(
            self, schedule_entry, schedule_entry.work_dirpath, in_progress=True
        )

        if test_results:
            schedule_entry.results = test_results
            log_dict(schedule_entry.debug, 'refreshed results during progress', test_results)

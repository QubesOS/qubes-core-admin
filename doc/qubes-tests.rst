:py:mod:`qubes.tests` -- Writing tests for qubes
================================================

Writing tests is very important for ensuring quality of code that is delivered.
Given test case may check for variety of conditions, but they generally fall
inside those two categories of conformance tests:

* Unit tests: these test smallest units of code, probably methods of functions,
  or even combination of arguments for one specific method.

* Integration tests: these test interworking of units.

We are interested in both categories.

There is also distinguished category of regression tests (both unit- and
integration-level), which are included because they check for specific bugs that
were fixed in the past and should not happen in the future. Those should be
accompanied with reference to closed ticked that describes the bug.

Qubes' tests are written using :py:mod:`unittest` module from Python Standard
Library for both unit test and integration tests.

Test case organisation
----------------------

Every module (like :py:mod:`qubes.vm.qubesvm`) should have its companion (like
``qubes.tests.vm.qubesvm``). Packages ``__init__.py`` files should be
accompanied by ``init.py`` inside respective directory under :file:`tests/`.
Inside tests module there should be one :py:class:`qubes.tests.QubesTestCase`
class for each class in main module plus one class for functions and global
variables. :py:class:`qubes.tests.QubesTestCase` classes should be named
``TC_xx_ClassName``, where ``xx`` is two-digit number. Test functions should be
named ``test_xxx_test_name``, where ``xxx`` is three-digit number. You may
introduce some structure of your choice in this number.

Integration tests for Qubes core features are stored in :file:`tests/integ/`
directory. Additional tests may be loaded from other packages (see extra test
loader below). Those tests are run only on real Qubes system and are not suitable
for running in VM or in Travis. Test classes of this category inherit from
:py:class:`qubes.tests.SystemTestCase`.

Writing tests
-------------

First of all, testing is art, not science. Testing is not panaceum and won't
solve all of your problems. Rules given in this guide and elsewhere should be
followed, but shouldn't be worshipped.

Test can be divided into three phases. The first part is setup phase. In this
part you should arrange for a test condition to occur. You intentionally put
system under test in some specific state. Phase two is executing test condition
-- for example you check some variable for equality or expect that some
exception is raised. Phase three is responsible for returning a verdict. This is
largely done by the framework.

When writing test, you should think about order of execution. This is the reason
of numbers in names of the classes and test methods. Tests should be written
bottom-to-top, that is, test setups that are ran later may depend on features
that are tested after but not the other way around. This is important, because
when encountering failure we expect the reason happen *before*, and not after
failure occured. Therefore, when encountering multiple errors, we may instantly
focus on fixing the first one and not wondering if any later problems may be
relevant or not. Some people also like to enable
:py:attr:`unittest.TestResult.failfast` feature, which stops on the first failed
test -- with wrong order this messes up their workflow.

Test should fail for one reason only and test one specific issue. This does not
mean that you can use one ``.assert*`` method per ``test_`` function: for
example when testing one regular expression you are welcome to test many valid
and/or invalid inputs, especcialy when test setup is complicated. However, if
you encounter problems during setup phase, you should *skip* the test, and not
fail it. This also aids interpretation of results.

You may, when it makes sense, manipulate private members of classes under tests.
This violates one of the founding principles of object-oriented programming, but
may be required to write tests in correct order if your class provides public
methods with circular dependencies. For example containers may check if added
item is already in container, but you can't test ``__contains__`` method without
something already inside. Don't forget to test the other method later.

When developing tests, it may be useful to pause the test on failure and inspect
running VMs manually. To do that, set ``QUBES_TEST_WAIT_ON_FAIL=1`` environment
variable. This will wait on keypress before cleaning up after a failed tests.
It's recommended to use this feature together with
:py:attr:`unittest.TestResult.failfast` feature (``-f`` option to unittest
runner). With pytest, use ``-x -s`` (``-s`` is needed for the keypress).

Running tests
^^^^^^^^^^^^^

Tests are run with pytest. In the source tree, ``./run-tests`` runs the unit
tests with coverage. It takes pytest options, for example
``./run-tests -x -k storage``.

In dom0, the tests are installed with the package. Give pytest the names of
the test modules to run, with ``--pyargs`` so that it takes module names
instead of file paths::

   sudo -E python3 -m pytest -v --pyargs qubes.tests.integ.basic

Most integration tests run their own qubesd, others use the system one. In
dom0, pytest runs the tests using the system qubesd first, stops it before
the first test running its own, and puts it back as it was at the end, also
on Ctrl-C or SIGTERM.

To use the system qubesd, a test requests the ``admin_app`` or ``make_vm``
fixture. pytest then runs it while qubesd runs. A test cannot use these
fixtures together with ``private_qubesd``. After the test, every DispVM
started during it is removed, also the ones you start by hand: do not use
the system while the tests run.

When a test using the system qubesd fails, qubesd's own errors are not in
the pytest report: read them with ``journalctl -u qubesd``.

To stop a run, press Ctrl-C or send SIGTERM. pytest finishes the current
test and its cleanup, then stops. Press Ctrl-C again to interrupt the current
test at once. Its cleanup may then not run, and test qubes may be left
behind.

At the end of the run, pytest starts or stops the system qubesd again, to
leave it as it was before the run. Ctrl-C and SIGTERM are ignored during
this step, so that qubesd is not left stopped.

Native pytest tests
^^^^^^^^^^^^^^^^^^^

New integration tests are plain pytest tests instead of
:py:class:`unittest.TestCase` classes. They need pytest 9 and pytest-asyncio
1.3 or later; the support is in :py:mod:`qubes.tests.plugin`. For example,
this per-template test written with :py:class:`qubes.tests.SystemTestCase`::

   import sys
   import qubes.tests

   class TC_00_ExampleMixin:
       def test_000_start(self):
           self.init_default_template(self.template)
           vm = self.app.add_new_vm(
               "AppVM", label="red", name=self.make_vm_name("vm")
           )
           self.loop.run_until_complete(vm.create_on_disk())
           self.app.save()
           self.loop.run_until_complete(vm.start())
           self.assertTrue(vm.is_running())

   def create_testcases_for_templates():
       yield from qubes.tests.create_testcases_for_templates(
           "TC_00_Example",
           TC_00_ExampleMixin,
           qubes.tests.SystemTestCase,
           module=sys.modules[__name__],
       )

   def load_tests(loader, tests, pattern):
       tests.addTests(
           loader.loadTestsFromNames(create_testcases_for_templates())
       )
       return tests

   qubes.tests.maybe_create_testcases_on_import(create_testcases_for_templates)

is written as a native pytest test like this::

   import pytest

   class TC_00_Example:
       __test__ = True

       async def test_000_start(self, private_qubesd, template):
           private_qubesd.init_default_template(template)
           app = private_qubesd.app
           vm = app.add_new_vm(
               "AppVM", label="red", name=private_qubesd.make_vm_name("vm")
           )
           await vm.create_on_disk()
           app.save()
           await vm.start()
           assert vm.is_running()

- openQA reports rely on a strict ``TC_*`` naming scheme, so we set
  ``__test__ = True`` to collect the test class (pytest only collects
  classes named ``Test*`` by default). In order to accommodate openQA
  naming conventions, tests taking a ``template`` argument must be defined
  in such a class.
- Declare async fixtures with
  ``@pytest_asyncio.fixture(loop_scope="session")``, so that they run on the
  same event loop as the tests that use them.
- A test taking a ``template`` argument runs once per template, like the
  classes made by :py:func:`qubes.tests.create_testcases_for_templates`;
  ``@pytest.mark.include_dom0`` adds a run with ``template=None``.
- Test qubes (named with the ``test-inst-`` prefix) are removed automatically
  after the test.
- ``private_qubesd`` is :py:class:`qubes.tests.SystemTestCase` as a fixture:
  qubesd runs inside the test process, on a copy of :file:`qubes.xml`. Use it
  for tests that need qubesd internals.
- Other tests use the system qubesd through the Admin API, with the
  ``admin_app`` and ``make_vm`` fixtures of :py:mod:`qubesadmin.tests.integ`
  (``qubes.tests.integ.misc`` for example). They are skipped outside dom0.

  - ``await make_vm(name, template=..., **properties)`` creates a qube named
    with the ``test-inst-`` prefix. It is removed after the test, and so are
    the DispVMs started during the test.
  - The global properties of the system (the settings of ``qubes-prefs``:
    default template, default netvm...) must be the same after the test as
    before it. A test that changed one fails, and the value is set back. Give
    the template and the netvm to the test's own qubes instead of changing a
    default. A test that must change a default, for example to test it,
    requests the ``allow_global_changes`` fixture: the value is still set
    back, but the test does not fail.
  - Starting a test qube can also start other qubes, its netvm for example.
    They keep running after the test. Features set on dom0 are not restored
    either: a test that changes them must undo them itself.
  - ``vm.run()`` and ``vm.run_service()`` give asyncio processes as in
    qubes-core-admin, but their stdin, stdout and stderr are pipes unless
    given (``stdout=None`` to inherit it).
  - The ``create_local_file`` fixture writes dom0 files that are removed
    after the test, and :py:func:`qubes.tests.plugin.has_failed` tells a
    fixture whether its test failed.

- An ``async def`` test fails after 900 seconds, or the time given by
  ``@pytest.mark.async_timeout(seconds)``. The setup and the teardown of
  each async fixture have the same 900 seconds limit. On slower machines,
  ``QUBES_TEST_TIMEOUT_FACTOR`` multiplies all these timeouts.
  Note: Code that blocks the event loop (``subprocess.run()``,
  ``time.sleep()``) cannot be interrupted by the timeout.
- A test that leaves tasks, loop callbacks, open file descriptors, Qubes or
  libvirt objects behind, never awaits a coroutine, or does not close a file,
  fails.
- With ``QUBES_TEST_WAIT_ON_FAIL=1``, a failed test waits for Enter on the
  terminal before its cleanup.

Special Qubes-specific considerations
-------------------------------------

Events
^^^^^^

:py:class:`qubes.tests.QubesTestCase` provides convenient methods for checking
if event fired or not: :py:meth:`qubes.tests.QubesTestCase.assertEventFired` and 
:py:meth:`qubes.tests.QubesTestCase.assertEventNotFired`. These require that
emitter is subclass of :py:class:`qubes.tests.TestEmitter`. You may instantiate
it directly::

   import qubes.tests

   class TC_10_SomeClass(qubes.tests.QubesTestCase):
       def test_000_event(self):
           emitter = qubes.tests.TestEmitter()
           emitter.fire_event('did-fire')
           self.assertEventFired(emitter, 'did-fire')

If you need to snoop specific class (which already is a child of
:py:class:`qubes.events.Emitter`, possibly indirect), you can define derivative
class which uses :py:class:`qubes.tests.TestEmitter` as mix-in::

   import qubes
   import qubes.tests

   class TestHolder(qubes.tests.TestEmitter, qubes.PropertyHolder):
       pass

   class TC_20_PropertyHolder(qubes.tests.QubesTestCase):
       def test_000_event(self):
           emitter = TestHolder()
           self.assertEventNotFired(emitter, 'did-not-fire')

Dom0
^^^^

Qubes is a complex piece of software and depends on number other complex pieces,
notably VM hypervisor or some other isolation provider. Not everything may be
testable under all conditions. Some tests (mainly unit tests) are expected to
run during compilation, but many tests (probably all of the integration tests
and more) can run only inside already deployed Qubes installation. There is
special decorator, :py:func:`qubes.tests.skipUnlessDom0` which causes test (or
even entire class) to be skipped outside dom0. Use it freely::

   import qubes.tests

   class TC_30_SomeClass(qubes.tests.QubesTestCase):
       @qubes.tests.skipUnlessDom0
       def test_000_inside_dom0(self):
           # this is skipped outside dom0
           pass

   @qubes.tests.skipUnlessDom0
   class TC_31_SomeOtherClass(qubes.tests.QubesTestCase):
       # all tests in this class are skipped
       pass

VM tests
^^^^^^^^

Some integration tests verifies not only dom0 part of the system, but also VM
part. In those cases, it makes sense to iterate them for different templates.
Additionally, list of the templates can be dynamic (different templates
installed, only some considered for testing etc).
This can be achieved by creating a mixin class with the actual tests (a class
inheriting just from :py:class:`object`, instead of
:py:class:`qubes.tests.SystemTestCase` or :py:class:`unittest.TestCase`) and
then create actual test classes dynamically using
:py:func:`qubes.tests.create_testcases_for_templates`.
Test classes created this way will have :py:attr:`template` set to the template
name under test and also this template will be set as the default template
during the test execution.
The function takes a test class name prefix (template name will be appended to
it after '_' separator), a classes to inherit from (in most cases the just
created mixin and :py:class:`qubes.tests.SystemTestCase`) and a current module
object (use `sys.modules[__name__]`). The function will return created test
classes but also add them to the appropriate module (pointed by the *module*
parameter). This should be done in two cases:

* :py:func:`load_tests` function - when test loader request list of tests
* on module import time, using a wrapper
  :py:func:`qubes.tests.maybe_create_testcases_on_import` (will call the
  function only if explicit list of templates is given, to avoid loading
  :file:`qubes.xml` when just importing the module)

An example boilerplate looks like this::

   def create_testcases_for_templates():
       return qubes.tests.create_testcases_for_templates('TC_00_AppVM',
           TC_00_AppVMMixin, qubes.tests.SystemTestCase,
           module=sys.modules[__name__])

   def load_tests(loader, tests, pattern):
       tests.addTests(loader.loadTestsFromNames(
           create_testcases_for_templates()))
       return tests

   qubes.tests.maybe_create_testcases_on_import(create_testcases_for_templates)

This will by default create tests for all the templates installed in the system.
Additionally, it is possible to control this process using environment
variables:

* `QUBES_TEST_TEMPLATES` - space separated list of templates to test
* `QUBES_TEST_LOAD_ALL` - create tests for all the templates (by inspecting
  the :file:`qubes.xml` file), even at module import time

This is dynamic test creation is intentionally made compatible with Nose2 test
runner and its load_tests protocol implementation.

Extra tests
^^^^^^^^^^^

Most tests live in this package, but it is also possible to store tests in other
packages while still using infrastructure provided here and include them in the
common test run. Loading extra tests is implemented in
:py:mod:`qubes.tests.extra`. To write test to be loaded this way, you need to
create test class(es) as usual. You can also use helper class
:py:class:`qubes.tests.extra.ExtraTestCase` (instead of
:py:class:`qubes.tests.SystemTestCase`) which provide few convenient functions
and hide usage of asyncio for simple cases (like `vm.start()`, `vm.run()`).

The next step is to register the test class(es). You need to do this by defining
entry point for your package. There are two groups:

* `qubes.tests.extra` - for general tests (called once)
* `qubes.tests.extra.for_template` - for per-VM tests (called for each template
  under test)

As a name in the group, choose something unique, preferably package name. An
object reference should point at the function that returns a list of test
classes.

Example :file:`setup.py`::

   from setuptools import setup

   setup(
       name='splitgpg',
       version='1.0',
       packages=['splitgpg'],
       entry_points={
           'qubes.tests.extra.for_template':
               'splitgpg = splitgpg.tests:list_tests',
       }
   )

The test loading process can be additionally controlled with environment
variables:

* `QUBES_TEST_EXTRA_INCLUDE` - space separated list of tests to include (named
  by a name in an entry point, `splitgpg` in the above example); if defined, only
  those extra tests will be loaded

* `QUBES_TEST_EXTRA_EXCLUDE` - space separated list of tests to exclude


Module contents
---------------

.. automodule:: qubes.tests
   :members:
   :show-inheritance:

.. vim: ts=3 sw=3 et tw=80

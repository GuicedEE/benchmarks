import json
import re
import io
import threading
import unittest
import tempfile
import zipfile
import subprocess
from pathlib import Path
from unittest.mock import patch
import image_provenance
from build import verify_framework
import stage_link_repository
import compare_builds
import render_performance
from render_performance import verify_build_runtime_sources
from publish_results import retained_images, compact
from compare import request, eligible_comparison, metric_counts, discovery_evidence, phase_evidence
from upstream import Upstream
from variants import select_variants, ordered_variants, paired_image_variants, guicedee_jar, runtime_flags
from prepare_jlink import verify_scanner_artifact, DISCOVERY_ENTRIES
from prepare_native import verify_quarkus_adapter
from prepare_native_metadata import relocate, transform, conditional_protobuf, rules
from import_native_trace import verify_sdk_inputs
from publish_native_profile import verify_profile_settings
from verify_latest import verify_retention
from summarize_native import sdk_evidence


class HarnessTest(unittest.TestCase):
    def test_all_frameworks_have_distinct_upstream_micronaut_artifacts(self):
        variants=select_variants('all',runtime='both',native=True,quarkus_dependencies='standard')
        self.assertEqual(9,len(variants))
        micronaut=[v for v in variants if v['framework']=='micronaut']
        self.assertEqual(['micronaut','micronaut-native'],[v['id'] for v in micronaut])
        self.assertTrue(all(v['dependencyMode']=='standard' for v in micronaut))
        self.assertEqual([],select_variants('micronaut',runtime='jlink'))
        self.assertEqual([('micronaut','compile'),('micronaut','package'),('micronaut-native','package')],
                         compare_builds.tasks(['micronaut','micronaut-native']))
        for v in micronaut:
            invocation=compare_builds.command(v['id'],'package','2.6.0')
            self.assertEqual('micronaut/pom.xml',invocation[invocation.index('-f')+1])
            self.assertEqual(v['runtime']=='native','-Pnative' in invocation)

    def test_cdi_config_is_separate_scanner_jvm_case(self):
        from variants import guicedee_project, guicedee_module
        baseline = select_variants(runtime='both')
        selected = select_variants(runtime='both', cdi_config=True)
        cdi = next(v for v in selected if v['id'] == 'guicedee-cdi')
        self.assertEqual([v for v in selected if v.get('configuration') != 'cdi-config'], baseline)
        self.assertEqual((cdi['discovery'], cdi['runtime']), ('scan', 'jre'))
        self.assertEqual(guicedee_project(cdi), 'guicedee-cdi')
        self.assertEqual(guicedee_module(cdi), 'bench.guicedee.cdi')
        self.assertEqual(guicedee_jar(cdi), 'comparison-guicedee-cdi-1.0-SNAPSHOT.jar')
        for options in [dict(runtime='native', discovery='scan'), dict(framework='quarkus')]:
            with self.assertRaises(ValueError):
                select_variants(cdi_config=True, **options)

    def test_cdi_runtime_matrix_retains_discovery_identity(self):
        from variants import guicedee_module, guicedee_project
        cases = [v for v in select_variants(framework='guicedee', runtime='both', native=True, cdi_config=True)
                 if v.get('configuration') == 'cdi-config']
        self.assertEqual({v['id'] for v in cases}, {'guicedee-cdi', 'guicedee-cdi-spi',
            'guicedee-cdi-jlink', 'guicedee-cdi-spi-jlink', 'guicedee-cdi-native'})
        native = next(v for v in cases if v['runtime'] == 'native')
        self.assertEqual(native['discovery'], 'spi')
        self.assertEqual(guicedee_module(native), 'bench.guicedee.cdi.spi')
        self.assertEqual(guicedee_project(native), 'guicedee-cdi-native')
        scanner = Path(__file__).resolve().parents[1]/'guicedee-cdi/src/main/java'
        spi = scanner.parents[3]/'guicedee-cdi-spi/src/main/java'
        for path in (scanner/'bench').rglob('*.java'):
            counterpart = spi/path.relative_to(scanner)
            if path.name == 'Main.java':
                scan_source, spi_source = path.read_text(), counterpart.read_text()
                scan_mode = 'discoveryMode = GuiceOptions.DiscoveryMode.SCAN'
                spi_mode = 'discoveryMode = GuiceOptions.DiscoveryMode.SPI'
                self.assertEqual(scan_source.count(scan_mode), 1)
                self.assertEqual(spi_source.count(spi_mode), 1)
                self.assertEqual(scan_source.replace(scan_mode, spi_mode), spi_source)
            else:
                self.assertEqual(path.read_bytes(), counterpart.read_bytes())

    def test_current_snapshot_rejects_unreferenced_batches_and_hashes(self):
        data = dict(groups={'jvm-default':dict(batches=['20261115-135709'])},
                    phases=[dict(batch='20261115-140817')],
                    batches={'20261115-135709':{}, '20261115-140817':{}}, inputSha256={})
        verify_retention(data)
        data['batches']['20261115-035518'] = {}
        with self.assertRaisesRegex(ValueError, 'exactly match'):
            verify_retention(data)
        del data['batches']['20261115-035518']
        data['inputSha256']['20261115-035518/summary.json'] = 'older-hash'
        with self.assertRaisesRegex(ValueError, 'Superseded batch hash'):
            verify_retention(data)

    def test_native_profile_rejects_stale_image_and_historical_comparisons(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'profile.json'
            raw = dict(currentImage='sha256:current', compilerStatistics={})
            path.write_text(json.dumps(raw))
            self.assertEqual(raw, render_performance.collect_native_profile(path, 'sha256:current'))
            with self.assertRaisesRegex(ValueError, 'current executable'):
                render_performance.collect_native_profile(path, 'sha256:older')
            raw['comparison'] = {}
            path.write_text(json.dumps(raw))
            with self.assertRaisesRegex(ValueError, 'only the current artifact'):
                render_performance.collect_native_profile(path, 'sha256:current')

    def test_native_platform_filter_preserves_linux_x64_tls_and_transport(self):
        recipe = (Path(__file__).resolve().parents[1]/'guicedee-native/build-native.sh').read_text()
        pattern = re.search(r"'-H:ExcludeResources=([^']+)'", recipe)[1]
        for name in ['conscrypt_openjdk_jni-windows-x86_64.dll',
                     'libconscrypt_openjdk_jni-linux-aarch_64.so',
                     'libconscrypt_openjdk_jni-osx-x86_64.dylib']:
            self.assertRegex('META-INF/native/'+name, pattern)
        for name in ['libconscrypt_openjdk_jni-linux-x86_64.so',
                     'libio_grpc_netty_shaded_netty_tcnative_linux_x86_64.so',
                     'libnetty_transport_native_epoll_x86_64.so']:
            self.assertNotRegex('META-INF/native/'+name, pattern)
        self.assertNotRegex('bench/windows-support.json', pattern)

    def test_native_profile_requires_actual_default_inclusion_settings(self):
        details = 'NATIVE_FULL_REFLECTION=false\nNATIVE_CLOUD_CONTROL_PLANE=false'
        verify_profile_settings(details)
        for key in ['NATIVE_FULL_REFLECTION', 'NATIVE_CLOUD_CONTROL_PLANE']:
            with self.assertRaisesRegex(ValueError, f'{key}=false'):
                verify_profile_settings(details.replace(f'{key}=false', f'{key}=true'))

    def test_published_diagnostics_keep_instrumentation_status(self):
        summary = dict(eligibleComparison=False, instrumented=True, performanceComparison=False,
                       allDiagnosticsPassed=True, scope='diagnostic', variants=[dict(id='guicedee')],
                       runs=[dict(variant='guicedee', run=1, instrumented=True, phaseEvidence=dict(verified=True))])
        environment = dict(arguments=dict(runs=1, requests=1, warmup=0, docker=True, tiered=False))
        published = compact(summary, environment)['summary']
        self.assertTrue(published['instrumented'])
        self.assertTrue(published['allDiagnosticsPassed'])
        self.assertFalse(published['eligibleComparison'])
        self.assertFalse(published['performanceComparison'])
        self.assertTrue(published['runs'][0]['phaseEvidence']['verified'])

    def test_publication_keeps_images_from_summary_only_diagnostics(self):
        batches = dict(runtime=dict(environment=dict(images={'guicedee':'runtime-image'}), summary=dict(runs=[])),
                       diagnostic=dict(summary=dict(runs=[dict(container=dict(image='diagnostic-image'))])))
        self.assertEqual({'runtime-image', 'diagnostic-image'}, retained_images(batches))

    def test_build_timing_rejects_native_sdks_that_do_not_match_trace(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(compare_builds, 'ROOT', Path(temporary)):
            root = Path(temporary)
            (root/'guicedee-native').mkdir()
            entries = []
            for name in ['firebase-admin', 'commercetools']:
                jar = root/f'repo/com/guicedee/services/{name}/test/{name}-test.jar'
                jar.parent.mkdir(parents=True)
                jar.write_bytes(b'original')
                entries.append(dict(name=jar.name, sha256=compare_builds.digest(jar)))
            (root/'guicedee-native/native-trace-inputs.json').write_text(json.dumps(dict(sdkJars=entries)))
            compare_builds.verify_native_inputs(root/'repo', 'test')
            jar.write_bytes(b'changed')
            with self.assertRaises(ValueError): compare_builds.verify_native_inputs(root/'repo', 'test')

    def test_build_runtime_report_rejects_older_workload_images(self):
        data = dict(builds=dict(sharedSources={'common/src/main/java/bench/Workload.java':'current'}),
                    groups={'jvm-default':dict(variants={'guicedee':dict(image='sha256:image')})})
        evidence = {'sha256:image':dict(sharedSourceHashes=[dict(path='common/src/main/java/bench/Workload.java', sha256='current')])}
        verify_build_runtime_sources(data, evidence)
        evidence['sha256:image']['sharedSourceHashes'][0]['sha256'] = 'older'
        with self.assertRaises(ValueError): verify_build_runtime_sources(data, evidence)

    def test_report_rejects_native_build_with_different_inclusion_policy(self):
        path = 'guicedee-native/native-excluded-providers.txt'
        data = dict(builds=dict(sharedSources={'common/src/main/java/bench/Workload.java':'same'},
                                nativeSources={path:'measured-policy'}), groups={},
                    nativeProfile=dict(sourceSha256={path:'measured-policy'}))
        verify_build_runtime_sources(data, {})
        data['builds']['nativeSources'][path] = 'different-policy'
        with self.assertRaisesRegex(ValueError, 'native policy source mismatch'):
            verify_build_runtime_sources(data, {})

    def test_build_comparison_includes_runnable_packaging_and_offline_clean(self):
        for variant in compare_builds.VARIANTS:
            invocation = compare_builds.command(variant, 'package', '2.6.0')
            self.assertIn('-o', invocation)
            self.assertIn('clean', invocation)
            if variant in ['guicedee', 'guicedee-scan', 'guicedee-cdi', 'guicedee-cdi-spi']:
                self.assertIn('dependency:copy-dependencies', invocation)
            if variant == 'quarkus-standard-native':
                self.assertIn('-Pnative', invocation)
                self.assertNotIn('-Dguiced.version=2.6.0', invocation)
            if variant.startswith('guicedee'):
                self.assertIn('-Dguiced.version=2.6.0', invocation)
            if variant.startswith('guicedee-cdi'):
                profile = next(a for a in invocation if a.startswith('-P'))
                self.assertIn('cdi-config', profile)
                if variant.endswith('-native'):
                    self.assertIn('cdi-native', profile)
                if variant.endswith('-jlink'):
                    self.assertIn('cdi-jlink', profile)
        schedule = compare_builds.tasks(compare_builds.VARIANTS)
        self.assertEqual(20, len(schedule))
        for run in range(1, 4):
            self.assertCountEqual(schedule, compare_builds.ordered(schedule, run))
        self.assertNotEqual(compare_builds.ordered(schedule, 1), compare_builds.ordered(schedule, 2))

    def test_build_publication_rejects_missing_failed_and_online_samples(self):
        data = dict(variants=['guicedee', 'quarkus-standard'], runs=1,
                    preparation=[dict(exitCode=0, buildSuccess=True) for _ in range(2)], samples=[])
        for variant, goal in compare_builds.tasks(data['variants']):
            data['samples'].append(dict(variant=variant, goal=goal, run=1, exitCode=0,
                buildSuccess=True, wallSeconds=1, evidence=['Compiling 2 source files'],
                command=compare_builds.command(variant, goal, '2.6.0')))
        compare_builds.validate(data)
        complete = json.loads(json.dumps(data))
        data['samples'].pop()
        with self.assertRaises(ValueError): compare_builds.validate(data)
        for change in [dict(exitCode=1), dict(buildSuccess=False), dict(wallSeconds=0),
                       dict(wallSeconds=float('nan')), dict(command=['clean', 'compile']), dict(evidence=['Nothing to compile'])]:
            data = json.loads(json.dumps(complete))
            data['samples'][0].update(change)
            with self.assertRaises(ValueError): compare_builds.validate(data)

    def test_build_checks_explicit_framework_inputs_before_native_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary)
            client = repository/'com/guicedee/client/2.6.0/client-2.6.0.jar'
            client.parent.mkdir(parents=True)
            with zipfile.ZipFile(client, 'w') as jar:
                jar.writestr('module-info.class', b'descriptor')
            with self.assertRaisesRegex(ValueError, 'IGuiceDiscovery'):
                verify_framework(repository, '2.6.0')
            with zipfile.ZipFile(client, 'a') as jar:
                jar.writestr('com/guicedee/client/services/IGuiceDiscovery.class', b'spi')
            verify_framework(repository, '2.6.0')
            with self.assertRaisesRegex(ValueError, 'native-image'):
                verify_framework(repository, '2.6.0', native=True)

    def test_staging_rejects_dependencies_outside_the_selected_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = root/'chosen-repository'
            repository.mkdir()
            (root/'guicedee/target').mkdir(parents=True)
            outside = root/'unselected.jar'
            outside.write_bytes(b'not-from-selected-repository')
            (root/'guicedee/target/classpath.txt').write_text(str(outside))
            with patch.object(stage_link_repository, 'ROOT', root):
                with self.assertRaisesRegex(ValueError, 'outside --repository'):
                    stage_link_repository.stage(repository, ['guicedee'])
            self.assertFalse((root/'docker/repository').exists())

    def test_staging_maps_this_checkouts_maven4_reactor_artifacts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = root/'chosen-repository'
            repository.mkdir()
            artifact = root/'.mvn/target/project-local-repo/dev.guicedee.benchmarks/common/1/common-1.jar'
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b'current-reactor-output')
            artifact.with_suffix('.pom').write_text('<project/>')
            model = Path('com/guicedee/bom/2.8.0-SNAPSHOT/bom-2.8.0-SNAPSHOT.pom')
            (repository/model).parent.mkdir(parents=True)
            (repository/model).write_text('<project/>')
            (root/'guicedee/target').mkdir(parents=True)
            (root/'guicedee/target/classpath.txt').write_text(str(artifact))
            with patch.object(stage_link_repository, 'ROOT', root):
                stage_link_repository.stage(repository, ['guicedee'])
            staged = root/'docker/repository/dev/guicedee/benchmarks/common/1/common-1.jar'
            self.assertEqual(artifact.read_bytes(), staged.read_bytes())
            self.assertTrue(staged.with_suffix('.pom').exists())
            self.assertTrue((root/'docker/repository'/model).is_file())

    def test_standard_quarkus_is_separate_and_provenance_cannot_be_mislabeled(self):
        variants = select_variants(runtime='native', quarkus_dependencies='standard')
        self.assertEqual(['guicedee-native','quarkus-standard-native'],[v['id'] for v in variants])
        shared = {'path':'common/src/main/java/bench/workload/Workload.java','sha256':'same'}
        wrapped = {'sourcesAtImageBuild':[shared, {'path':'quarkus-native/native-metadata-inputs.json',
                    'content':json.dumps([{'sdk':name,'jarSha256':'wrapped-'+name} for name in ['firebase-admin','commercetools']])}]}
        standard = {'dependencyMode':'standard','sourcesAtImageBuild':[shared], 'resolvedDependencies':[],
                    'sdkJars':[{'path':path,'sha256':'upstream-'+path} for path in
                               ['com/google/firebase/firebase-admin/9.12.0/sdk.jar',
                                'com/commercetools/sdk/commercetools-sdk-java-api/20.4.0/sdk.jar']]}
        provenances = dict(zip([v['id'] for v in variants],[wrapped,standard]))
        evidence = sdk_evidence(variants,provenances)
        self.assertFalse(evidence['sdkHashesMatch'])
        self.assertEqual('independent-upstream-vs-wrapped',evidence['dependencyComparison'])
        with self.assertRaises(ValueError): sdk_evidence(variants,dict.fromkeys(provenances,wrapped))
        standard['sourcesAtImageBuild'] = [dict(shared,sha256='changed')]
        with self.assertRaises(ValueError): sdk_evidence(variants,provenances)
        standard['sourcesAtImageBuild'] = [shared]
        standard['resolvedDependencies'] = [{'path':'com/guicedee/services/firebase-admin/wrapper.jar'}]
        with self.assertRaises(ValueError): sdk_evidence(variants,provenances)

    def test_sdk_shade_recipe_accepts_both_embedded_pom_versions(self):
        for version in ['4.0.0','4.1.0']:
            pom=f'<project xmlns="http://maven.apache.org/POM/{version}"><relocations><relocation><pattern>io.netty</pattern><shadedPattern>private.io.netty</shadedPattern><excludes><exclude>io.netty.keep.**</exclude></excludes></relocation></relocations></project>'
            recipe=rules(io.BytesIO(pom.encode()))
            self.assertEqual('private.io.netty.channel.epoll',relocate('io.netty.channel.epoll',recipe))
            self.assertEqual('io.netty.keep.API',relocate('io.netty.keep.API',recipe))

    def test_protobuf_metadata_retains_members_and_existing_conditions(self):
        entries=[{'name':'UnusedMessage','allPublicMethods':True},
                 {'name':'UsedMessage','condition':{'typeReachable':'Client'},'methods':[{'name':'parse'}]}]
        result=conditional_protobuf(entries)
        self.assertEqual({'typeReachable':'UnusedMessage'},result[0]['condition'])
        self.assertTrue(result[0]['allPublicMethods'])
        self.assertEqual({'typeReachable':'Client'},result[1]['condition'])
        self.assertEqual([{'name':'parse'}],result[1]['methods'])

    def test_paired_images_preserve_artifacts_and_reverse_execution_order(self):
        bases=select_variants('guicedee',runtime='jlink')
        variants=paired_image_variants(bases,'baseline','candidate')
        self.assertEqual(4,len({v['id'] for v in variants}))
        self.assertEqual(['baseline','candidate']*2,[v['imageTag'] for v in variants])
        self.assertEqual(['guicedee-jlink']*2+['guicedee-scan-jlink']*2,[v['imageArtifact'] for v in variants])
        self.assertEqual(list(reversed(bases)),ordered_variants(bases,2))
        self.assertEqual(list(reversed(variants)),ordered_variants(variants,2))
        self.assertEqual(['comparison-guicedee-1.0-SNAPSHOT.jar']*2+['comparison-guicedee-scan-1.0-SNAPSHOT.jar']*2,
                         [guicedee_jar(v) for v in variants])
        with self.assertRaises(ValueError): paired_image_variants(bases,'same','same')
        native=paired_image_variants(select_variants(runtime='native'),'before','after')
        self.assertEqual(['guicedee-native']*2+['quarkus-native']*2,[v['imageArtifact'] for v in native])
        self.assertTrue(all(v['runtime']=='native' for v in native))
        self.assertTrue(all('-XX:TieredStopAtLevel=1' not in runtime_flags(v,['-Xmx384m','-XX:TieredStopAtLevel=1']) for v in native))

    def test_workload_phase_waits_for_completion_and_preserves_disabled_stage(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary)
            probe=directory/'TraceProbe.java'
            probe.write_text('''package bench.workload;
import java.io.*;
import java.util.concurrent.*;
public class TraceProbe {
  public static void main(String[] args) {
    var pending = new CompletableFuture<String>();
    var output = new ByteArrayOutputStream();
    var original = System.out;
    System.setOut(new PrintStream(output));
    var trace = WorkloadTrace.start("pending", true);
    var result = trace.complete(trace.async("network", () -> pending));
    if (result.toCompletableFuture().isDone() || output.size()!=0) throw new AssertionError("Premature completion");
    pending.complete("done");
    if (!result.toCompletableFuture().join().equals("done")) throw new AssertionError();
    var disabled = WorkloadTrace.start("disabled", false);
    if (disabled.async("network", () -> pending)!=pending || disabled.complete(pending)!=pending) throw new AssertionError("Disabled observer changed stage");
    var failure = new CompletableFuture<String>();
    var failedTrace = WorkloadTrace.start("failed", true);
    var failedResult = failedTrace.complete(failedTrace.async("network", () -> failure));
    failure.completeExceptionally(new IllegalStateException("expected"));
    if (!failedResult.toCompletableFuture().isCompletedExceptionally()) throw new AssertionError("Failure lost");
    System.setOut(original);
    System.out.print(output);
  }
}''')
            source=next((Path(__file__).resolve().parents[1]/'common/src/main/java').rglob('WorkloadTrace.java'))
            subprocess.run(['javac','-d',temporary,str(source),str(probe)],check=True,capture_output=True,text=True)
            output=subprocess.check_output(['java','-cp',temporary,'bench.workload.TraceProbe'],text=True)
            rows=[json.loads(line.removeprefix('BENCH_PHASE ')) for line in output.splitlines()]
            self.assertEqual(['pending','failed'],[row['operation'] for row in rows])
            self.assertEqual([True,False],[row['success'] for row in rows])
            self.assertEqual([True,False],[row['events'][0]['success'] for row in rows])

    def test_instrumented_runs_cannot_be_ranked_and_missing_phase_evidence_fails(self):
        variants=select_variants('guicedee')
        rows=[{'variant':v['id'],'run':1,'eligible':True,'instrumented':True} for v in variants]
        self.assertFalse(eligible_comparison(rows,1,variants))
        with tempfile.TemporaryDirectory() as temporary:
            self.assertFalse(phase_evidence('',Path(temporary),'guicedee')['verified'])
            self.assertFalse(phase_evidence('',Path(temporary),'quarkus')['verified'])
            operations=[{'operation':name,'success':True,'events':[]} for name in
                        ['workload-construction','workload-construction','first-quote','first-firestore']]
            log='\n'.join('BENCH_PHASE '+json.dumps(op) for op in operations)
            self.assertTrue(phase_evidence(log,Path(temporary),'quarkus')['verified'])
            self.assertFalse(phase_evidence(log+'\nBENCH_PHASE '+json.dumps(operations[-1]),Path(temporary),'quarkus')['verified'])

    def test_native_trace_rejects_stale_or_unidentified_sdk_images(self):
        inputs=[{'name':'sdk.jar','sha256':'current'}]
        verify_sdk_inputs(inputs,inputs)
        with self.assertRaises(ValueError):verify_sdk_inputs([],inputs)
        with self.assertRaises(ValueError):verify_sdk_inputs([{'name':'sdk.jar','sha256':'old'}],inputs)

    def test_sdk_native_metadata_preserves_hosted_and_jni_apis(self):
        rules=[('org','private.org',['org.graalvm','org.conscrypt']),('io','private.io',[])]
        self.assertEqual('--initialize-at-run-time=private.io.grpc.netty,org.conscrypt',
                         relocate('--initialize-at-run-time=io.grpc.netty,org.conscrypt',rules))
        self.assertEqual(r'\Qprivate/io/grpc/Netty\E',relocate(r'\Qio/grpc/Netty\E',rules))
        self.assertEqual('org.graalvm.nativeimage.hosted.Feature',relocate('org.graalvm.nativeimage.hosted.Feature',rules))
        self.assertEqual('--initialize-at-build-time=private.io.netty',
                         relocate('--initialize-at-build-time=io.netty',[('io.netty','private.io.netty',[])]))
        self.assertEqual({'name':'private.io.grpc.netty.shaded.io.netty.Foo'},transform({'name':'io.grpc.netty.shaded.io.netty.Foo'},rules))

    def test_native_rejects_different_adapter_bytecode_or_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            a,b=Path(temporary)/'jvm.jar',Path(temporary)/'native.jar'
            def write(path,code=b'same',properties=b'same'):
                with zipfile.ZipFile(path,'w') as jar:
                    jar.writestr('bench/quarkus/Resource.class',code)
                    jar.writestr('application.properties',properties)
            write(a);write(b);verify_quarkus_adapter(a,b)
            write(b,code=b'different')
            with self.assertRaises(AssertionError):verify_quarkus_adapter(a,b)
            write(b,properties=b'different')
            with self.assertRaises(AssertionError):verify_quarkus_adapter(a,b)

    def test_native_is_explicit_preserves_spi_and_never_receives_jit_flags(self):
        variants=select_variants(runtime='both',native=True)
        self.assertEqual(7,len(variants))
        native=variants[-1]
        self.assertEqual('quarkus-native',native['id'])
        self.assertEqual([native],select_variants('quarkus',runtime='native'))
        self.assertEqual([variants[-2]],select_variants('guicedee',runtime='native'))
        self.assertEqual('spi',variants[-2]['discovery'])
        self.assertEqual([],select_variants('guicedee','scan',runtime='native'))
        flags=['-Xms128m','-Xmx384m','-XX:ActiveProcessorCount=2','-XX:TieredStopAtLevel=1']
        self.assertEqual(flags[:-1],runtime_flags(native,flags))
        self.assertEqual(flags,runtime_flags(variants[0],flags))

    def test_provenance_captures_defaults_but_not_private_local_overrides(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'guicedee').mkdir()
            (root/'guicedee/.env').write_text('TELEMETRY_ENABLED=false\n')
            (root/'guicedee/.env.local').write_text('PRIVATE_OVERRIDE=do-not-archive\n')
            (root/'.git').mkdir()
            (root/'.git/private.xml').write_text('VCS metadata must not enter image provenance')
            with patch.object(image_provenance, 'ROOT', root):
                result = image_provenance.capture()
            self.assertEqual(['guicedee/.env'], [s['path'] for s in result['sourcesAtImageBuild']])
            self.assertNotIn('do-not-archive', json.dumps(result))

    def test_incomplete_duplicate_failed_and_single_variant_results_cannot_rank(self):
        variants = select_variants(runtime='both')
        rows = [{'variant':v['id'], 'run':run, 'eligible':True} for v in variants for run in [1,2]]
        self.assertTrue(eligible_comparison(rows, 2, variants))
        self.assertFalse(eligible_comparison([], 2, variants))
        self.assertFalse(eligible_comparison(rows[:-1], 2, variants))
        self.assertFalse(eligible_comparison(rows[:-1]+[rows[0]], 2, variants))
        self.assertFalse(eligible_comparison(rows[:-1]+[dict(rows[-1],eligible=False)], 2, variants))
        self.assertFalse(eligible_comparison([rows[0]], 1, variants[:1]))

    def test_variants_select_distinct_artifacts_and_rotate_order(self):
        variants = select_variants(runtime='both')
        self.assertEqual(['guicedee','guicedee-scan','quarkus','guicedee-jlink','guicedee-scan-jlink'], [v['id'] for v in variants])
        self.assertNotEqual(guicedee_jar(variants[0]), guicedee_jar(variants[1]))
        self.assertEqual(['guicedee-scan-jlink'], [v['id'] for v in select_variants('guicedee','scan','jlink')])
        for run in range(1,7): self.assertCountEqual(variants, ordered_variants(variants,run))
        self.assertNotEqual(ordered_variants(variants,1),ordered_variants(variants,2))

    def test_scanner_artifact_rejects_hidden_provider_and_different_business_bytecode(self):
        with tempfile.TemporaryDirectory() as temporary:
            spi, scan = Path(temporary)/'spi.jar', Path(temporary)/'scan.jar'
            with zipfile.ZipFile(spi,'w') as jar:
                for entry in DISCOVERY_ENTRIES: jar.writestr(entry,b'provider')
                jar.writestr('module-info.class',b'spi-descriptor')
                jar.writestr('bench/guicedee/rest/Resource.class',b'business')
            def write_scan(bytecode, provider=False, descriptor=True):
                with zipfile.ZipFile(scan,'w') as jar:
                    if descriptor: jar.writestr('module-info.class',b'scanner-descriptor')
                    jar.writestr('bench/guicedee/rest/Resource.class',bytecode)
                    if provider: jar.writestr('bench/guicedee/BenchmarkDiscovery.class',b'provider')
            write_scan(b'business')
            verify_scanner_artifact(spi,scan)
            write_scan(b'business',provider=True)
            with self.assertRaises(AssertionError): verify_scanner_artifact(spi,scan)
            write_scan(b'different')
            with self.assertRaises(AssertionError): verify_scanner_artifact(spi,scan)
            write_scan(b'business',descriptor=False)
            with self.assertRaises(AssertionError): verify_scanner_artifact(spi,scan)

    def test_scanner_launcher_allows_only_the_discovery_enum_difference(self):
        with tempfile.TemporaryDirectory() as temporary:
            spi, scan = Path(temporary)/'spi.jar', Path(temporary)/'scan.jar'
            with zipfile.ZipFile(spi, 'w') as jar:
                for entry in DISCOVERY_ENTRIES: jar.writestr(entry, b'provider')
                jar.writestr('module-info.class', b'spi-descriptor')
                jar.writestr('bench/guicedee/Main.class', b'bootstrap\x01\x00\x03SPIsettings')
            def scanner(suffix):
                with zipfile.ZipFile(scan, 'w') as jar:
                    jar.writestr('module-info.class', b'scanner-descriptor')
                    jar.writestr('bench/guicedee/Main.class', b'bootstrap\x01\x00\x04SCAN' + suffix)
            scanner(b'settings')
            verify_scanner_artifact(spi, scan)
            scanner(b'different-settings')
            with self.assertRaises(AssertionError): verify_scanner_artifact(spi, scan)

    def test_metric_parser_requires_actual_samples(self):
        self.assertEqual({}, metric_counts('# HELP benchmark_quotes Counter\n# TYPE benchmark_quotes counter\n'))
        self.assertEqual({'benchmark_quotes_total{scope="application"}':2}, metric_counts('benchmark_quotes_total{scope="application"} 2.0\n'))

    def test_discovery_evidence_requires_the_requested_scanner_and_both_deployments(self):
        deployed = 'Deploying Verticle: bench.guicedee.rest - pool\nDeploying Verticle: bench.guicedee.service - pool'
        self.assertTrue(discovery_evidence(deployed,'spi')['verified'])
        self.assertFalse(discovery_evidence(deployed,'scan')['verified'])
        scanning = 'Initializing ClassGraph scanner for dependency discovery\n'+deployed
        self.assertTrue(discovery_evidence(scanning,'scan')['verified'])
        self.assertFalse(discovery_evidence(scanning,'spi')['verified'])
        self.assertFalse(discovery_evidence('Initializing ClassGraph scanner for dependency discovery','scan')['verified'])

    def test_fixture_requires_auth_and_records_retry_attempts(self):
        server=Upstream();thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base=f'http://127.0.0.1:{server.server_port}'
        try:
            self.assertEqual(401, request(base,'/benchmark')[0])
            self.assertEqual(401, request(base,'/oauth/token',raw=b'grant_type=client_credentials')[0])
            self.assertEqual(200, request(base,'/oauth/token',raw=b'grant_type=client_credentials',headers={'Authorization':'Basic Zml4dHVyZTpmaXh0dXJl'})[0])
            self.assertEqual([503,503,200],[request(base,'/flaky/test')[0] for _ in range(3)])
            self.assertEqual(3,server.counts['/flaky/test'])
            self.assertEqual(400,request(base,'/benchmark/graphql',{'query':'{ inventoryEntries }'})[0])
            self.assertEqual(200,request(base,'/benchmark/graphql',{'query':'{ inventoryEntries }'},headers={'Authorization':'Bearer fixture-token'})[0])
        finally:server.shutdown();server.server_close()


if __name__=='__main__':unittest.main()

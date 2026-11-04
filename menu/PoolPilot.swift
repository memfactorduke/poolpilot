import Darwin
import Foundation

@main
struct PoolPilot {
    static func main() {
        let bundle = Bundle.main
        guard let resources = bundle.resourceURL,
              let home = bundle.object(forInfoDictionaryKey: "PoolPilotPythonHome") as? String,
              let library = bundle.object(forInfoDictionaryKey: "PoolPilotPythonLibrary") as? String
        else { exit(1) }

        let script = resources.appending(path: "menu/poolpilot.py").path
        setenv("PYTHONHOME", home, 1)
        setenv("PYTHONPATH", resources.appending(path: "python").path, 1)
        setenv("PYTHONNOUSERSITE", "1", 1)
        setenv("PYTHONDONTWRITEBYTECODE", "1", 1)
        setenv("POOLPILOT_SCRIPT", script, 1)
        if let url = bundle.object(forInfoDictionaryKey: "PoolPilotURL") as? String {
            setenv("POOLPILOT_URL", url, 1)
        }
        let arguments = [script] + Array(CommandLine.arguments.dropFirst())
        guard let data = try? JSONEncoder().encode(arguments),
              let argumentJSON = String(data: data, encoding: .utf8) else { exit(1) }
        setenv("POOLPILOT_ARGUMENTS", argumentJSON, 1)

        guard let handle = dlopen(library, RTLD_NOW | RTLD_GLOBAL),
              let initializeSymbol = dlsym(handle, "Py_Initialize"),
              let runSymbol = dlsym(handle, "PyRun_SimpleString") else {
            fputs("PoolPilot could not load its Python runtime.\n", stderr)
            exit(1)
        }
        let initialize = unsafeBitCast(initializeSymbol, to: (@convention(c) () -> Void).self)
        let run = unsafeBitCast(runSymbol, to: (@convention(c) (UnsafePointer<CChar>) -> Int32).self)
        initialize()
        let program = """
        import os, sys, json, runpy
        sys.argv = json.loads(os.environ['POOLPILOT_ARGUMENTS'])
        sys.path.insert(0, os.path.dirname(os.environ['POOLPILOT_SCRIPT']))
        runpy.run_path(os.environ['POOLPILOT_SCRIPT'], run_name='__main__')
        """
        let result = program.withCString { run($0) }
        exit(result == 0 ? 0 : 1)
    }
}

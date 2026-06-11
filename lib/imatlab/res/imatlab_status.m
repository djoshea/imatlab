function imatlab_status()
    % IMATLAB_STATUS Print imatlab kernel status to the MATLAB console.
    %
    %   Reports the kernel installation path, the Python executable running
    %   the kernel, and whether tab completion (via the MathWorks language
    %   server) is enabled.

    kernel_path = getenv('IMATLAB_KERNEL_PATH');
    python_exe = getenv('IMATLAB_PYTHON_EXE');
    comp_status = getenv('IMATLAB_COMPLETIONS_STATUS');
    comp_path = getenv('IMATLAB_COMPLETIONS_PATH');

    fprintf('imatlab kernel status\n');
    fprintf('---------------------\n');
    fprintf('  Kernel path:    %s\n', value_or_unknown(kernel_path));
    fprintf('  Python exe:     %s\n', value_or_unknown(python_exe));
    if isempty(comp_status)
        fprintf('  Tab completion: unknown (kernel did not report status)\n');
    else
        fprintf('  Tab completion: %s\n', comp_status);
        if ~isempty(comp_path)
            fprintf('    matlabls path: %s\n', comp_path);
        end
    end
end

function s = value_or_unknown(s)
    if isempty(s)
        s = '<unknown>';
    end
end

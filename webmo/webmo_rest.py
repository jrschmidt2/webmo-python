import requests
import json
import asyncio
import time

try:
    from IPython.display import display, clear_output, Javascript, Image
    has_ipython = True
except ImportError:
    has_ipython = False

#the job results each property needs, for error messages
_PROPERTY_DATA = {
    "dipole_moment": "dipole moment",
    "partial_charges": "partial charge",
    "vibrational_mode": "vibrational",
    "ir_spectrum": "vibrational (IR)",
    "raman_spectrum": "Raman",
    "vcd_spectrum": "VCD",
    "uvvis_spectrum": "excited-state (UV-Vis)",
    "hnmr_spectrum": "NMR",
    "cnmr_spectrum": "NMR",
}

class UnsupportedServerError(RuntimeError):
    """The WebMO server is too old for the requested feature."""


class SessionExpiredError(requests.exceptions.HTTPError):
    """The REST session token has expired or was revoked (HTTP 401); log in again."""


class MFARequiredError(requests.exceptions.HTTPError):
    """The account uses multi-factor authentication, and no MFA code was given (non-interactive login)."""

#wait_for_job's default polling: (seconds since the wait began, poll interval in seconds), in order
_WAIT_SCHEDULE = ((60, 5), (6 * 60, 30), (16 * 60, 60), (76 * 60, 120))
_WAIT_LATE_INTERVAL = 300
_WAIT_MAX_RETRY_INTERVAL = 600
_FINISHED = ('complete', 'failed')


class WebMOREST:
    """The WebMOREST class provides an object-oriented Python API for the WebMO REST interface.
    
    The WebMOREST class provides a simple Python API to access the WebMO REST interface.

    Logging in with a password creates a REST session that this object owns: close() ends it, as
    does leaving a "with" block or deleting the object. WebMOREST.from_token() instead uses an
    existing session, which is never ended by this object.
    """

    _owns_session = False
    _timeout = None
    _expires = None
    _use_auth_headers = None  #None until known: True sends X-WebMO-Username/X-WebMO-Token headers
    _init_javascript = True
    _callback_listener = None
    _renderer = None

    def __init__(self, base_url, username, password="", expiration=24, totp="", recovery_code="", timeout=None,
                 interactive=True, label="", auth_headers=None):
        """Constructor for WebMOREST

        This constructor generates a WebMOREST object and also generates and stores a newly
        session token.

        Args:
            base_url(str): The base URL (ending in rest.cgi) of the WeBMO rest endpoint
            username(str): The WebMO username
            password(str, optional): The WebMO password; if omitted, this is supplied interactively
                (unless interactive is False)
            expiration(int, optional): The expiration time (in hours) of the REST session token; over 24
                requests a long-lived session (WebMO 27 Enterprise), capped by the server's maxSessionDays
            totp(str, optional): The current TOTP code from an authenticator app, for users with MFA enabled;
                if omitted and MFA is required, a TOTP or recovery code is supplied interactively
                (unless interactive is False)
            recovery_code(str, optional): A single-use MFA recovery code, as an alternative to totp
            timeout(float or tuple, optional): The timeout of each REST request, in seconds, as for
                the requests package: a number, or (connect, read); the default None waits indefinitely
            interactive(bool, optional): Whether to prompt for a missing password or MFA code; False
                (e.g. in a server, or a script without a terminal) raises an exception instead
            label(str, optional): A name for a long-lived session (e.g. "Claude"), shown to the user
                under Connected Apps, from which it can be revoked; the server's default is "API"
            auth_headers(bool, optional): Whether to send the session credentials in request headers
                rather than in the URL; the default None uses headers if the server supports them

        Returns:
            object: The newly constructed WebMO object

        Raises:
            ValueError: No password was given, and interactive is False
            MFARequiredError: The account needs an MFA code, none was given, and interactive is False
            requests.HTTPError: The login failed (e.g. a wrong password or MFA code, or a lockout)
        """
        from getpass import getpass

        #prompt for WebMO password if not specified
        if not password:
            if not interactive:
                raise ValueError("A password is needed to log in as %s" % username)
            password=getpass(prompt="Enter WebMO password for user %s:" % username)
        #obtain a REST token using the specified credentials
        login={'username' : username, 'password' : password, 'expiration' : expiration,
            'totp' : totp, 'recoveryCode' : recovery_code}
        if label:
            login['label'] = label
        r = requests.post(base_url + '/sessions', data=login, timeout=timeout)
        #prompt for an MFA code if required but not specified; a request without a code
        #does not count as a failed MFA attempt, and a lockout is reported as an error below
        if not totp and not recovery_code and WebMOREST._is_mfa_required(r):
            if not interactive:
                raise MFARequiredError("401 Unauthorized: user %s needs an MFA code (totp or recovery_code) to log in"
                                       "\nResponse Body: %s" % (username, r.text[:500]), response=r)
            code = input("Enter WebMO MFA code (or recovery code) for user %s:" % username).strip()
            if code.isdigit():
                login['totp'] = code
            else:
                login['recoveryCode'] = code
            r = requests.post(base_url + '/sessions', data=login, timeout=timeout)
        WebMOREST._check_status(r, login=True) #raise an exception if there is a problem with the request

        self._base_url = base_url
        session = r.json()
        self._credentials = {'username': session['username'], 'token': session['token']}
        #servers older than WebMO 27 don't report the expiration time
        self._expires = session.get('expires') or time.time() + expiration * 3600
        self._timeout = timeout
        self._use_auth_headers = auth_headers
        self._owns_session = True

    @classmethod
    def from_token(cls, base_url, username, token, timeout=None, auth_headers=None, expires=None):
        """Returns a WebMOREST object that uses an existing REST session.

        No request is made, so an invalid or expired token is reported (as SessionExpiredError) by
        the first call that uses it. The session is never ended by this object: close() leaves it
        open, so that whoever created it can keep using it.

        Args:
            base_url(str): The base URL (ending in rest.cgi) of the WebMO rest endpoint
            username(str): The WebMO username the session belongs to
            token(str): The REST session token
            timeout(float or tuple, optional): The timeout of each REST request, as for the constructor
            auth_headers(bool, optional): As for the constructor; with the default None, whether the
                server supports header credentials is checked on the first request
            expires(float, optional): The session's expiration time (Unix time), if known

        Returns:
            object: The new WebMOREST object
        """
        self = cls.__new__(cls)
        self._base_url = base_url
        self._credentials = {'username': username, 'token': token}
        self._timeout = timeout
        self._use_auth_headers = auth_headers
        self._expires = expires
        return self

    @property
    def username(self):
        """The WebMO username of this REST session."""
        return self._credentials['username']

    @property
    def token(self):
        """The token of this REST session."""
        return self._credentials['token']

    @property
    def expires(self):
        """When this REST session expires (Unix time), or None if unknown (e.g. from_token without expires)."""
        return self._expires

    @property
    def auth_headers(self):
        """Whether the session credentials are sent in request headers (True) or the URL (False)."""
        return self._uses_auth_headers()

    def _uses_auth_headers(self):
        #ask the server once: WebMO 27+ reports authHeaders when the X-WebMO-Probe header reaches it,
        #which also shows that no proxy on the way drops custom headers
        if self._use_auth_headers is None:
            try:
                r = requests.get(self._base_url + "/status", headers={'X-WebMO-Probe': '1'}, timeout=self._timeout or 30)
                self._use_auth_headers = bool(r.status_code == 200 and r.json().get('authHeaders'))
            except Exception:
                self._use_auth_headers = False
        return self._use_auth_headers

    @property
    def _auth(self):
        #the credentials to send as request parameters: none when they go in headers
        return {} if self._uses_auth_headers() else dict(self._credentials)

    @_auth.setter
    def _auth(self, credentials):
        #kept for code that sets the credentials directly: they are then sent as parameters
        self._credentials = dict(credentials)
        self._use_auth_headers = False

    @property
    def _auth_headers(self):
        #the credentials to send as request headers: none when they go in parameters
        if not self._uses_auth_headers():
            return {}
        return {'X-WebMO-Username': self._credentials['username'], 'X-WebMO-Token': self._credentials['token']}

    def detach(self):
        """Gives up this object's ownership of its REST session, so that close() and deleting the
        object leave the session open (e.g. to save the token for later use, or hand it to another
        process). Returns the session token.
        """
        self._owns_session = False
        return self.token

    def close(self):
        """Shuts down any image renderer and Jupyter callback listener, and ends the REST session if
        this object created it (by logging in with a password). Calling it again does nothing.
        """
        if self._callback_listener is not None:
            listener, self._callback_listener = self._callback_listener, None
            listener.close()
        self.close_renderer()
        if self._owns_session and hasattr(self, '_credentials'):
            self._owns_session = False
            #a failed logout is not an error: the session expires anyway
            try:
                if self._use_auth_headers:
                    requests.delete(self._base_url + '/sessions', headers=self._auth_headers, timeout=self._timeout or 30)
                else:
                    requests.delete(self._base_url + '/sessions', params=self._credentials, timeout=self._timeout or 30)
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        """Destructor for WebMOREST

        This destructor calls close(), which ends the REST session if this object created it.
        """
        #this may run during interpreter shutdown, when modules are already being released
        try:
            self.close()
        except Exception:
            pass

    #
    # Users resource
    # 
    def get_users(self):
        """Fetches a list of available WebMO users
        
        This call returns a list of available WebMO users. For non-administrative users, this will be
        only the current authenticated user. For group administrators, this call will return all users
        in the group. For system administrators, this call will return all system users.
        
        Returns:
            A list of users
        """
        
        r = requests.get(self._base_url + "/users", params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()["users"]
        
    def get_user_info(self, username):
        """Returns information about the specified user
        
        This call returns a JSON formatted string summarizing information about the requested user. For non-
        administrative users, only requests for the authenticated user will be accepted.
        
        Arguments:
            username(str): The username about whom to return information
            
        Returns:
            A JSON formatted string summarizing the user information
        """
        
        r = requests.get(self._base_url + "/users/%s" % username, params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()

    #
    # Groups resource
    # 
    def get_groups(self):
        """Fetches a list of available WebMO groups
        
        This call returns a list of available WebMO groups. For non-administrative users, this will be
        only the current authenticated group. For system administrators, this call will return all system groups.
        
        Returns:
            A list of groups
        """
        
        r = requests.get(self._base_url + "/groups", params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()["groups"]
        
    def get_group_info(self, groupname):
        """Returns information about the specified group
        
        This call returns a JSON formatted string summarizing information about the requested group. For non-
        administrative users, only requests for the authenticated group will be accepted.
        
        Arguments:
            groupname(str): The groupname about whom to return information
            
        Returns:
            A JSON formatted string summarizing the group information
        """
        
        r = requests.get(self._base_url + "/groups/%s" % groupname, params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()
        
        
    #
    # Folders resource
    # 
    def get_folders(self, target_user=""):
        """Fetches a list of folders owned by the current user or the specified target user
        
        This call returns a list of available folders. Administrative users must specify the target user,
        otherwise the folders owned by the current user are returned.
        
        Arguments:
            target_user(str, optional): The target username whose folders are retrieved. Otherwise, uses the authenticated user.
        
        Returns:
            A list of folders
        """
        
        #append other relevant parameters
        params = self._auth.copy()
        params.update({'user' : target_user})
        r = requests.get(self._base_url + "/folders", params=params, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()["folders"]
    
    #
    # Jobs resource
    #
    def get_jobs(self, engine="", status="", folder_id="", job_name="", target_user=""):
        """Fetches a list of jobs satisfying the specified filter criteria
        
        This call returns a list of available jobs owned by the current user or (for administrative users)
        the specified target user AND the specified filter criteria.
        
        Arguements:
            engine(str, optional): Filter by specified computational engine
            status(str, optional): Filter by job status
            folder_id(str, optional): Filter by folder ID (not name!)
            target_user(str, optional): The target username whose jobs are retrieved. Otherwise, uses the authenticated user.
        
        Returns:
            A list of jobs meeting the specified criteria
        """
                
        #append other relevant paramters
        params = self._auth.copy()
        params.update({'engine' : engine, 'status' : status, 'folderID' : folder_id, 'jobName' : job_name, 'user' : target_user})
        r = requests.get(self._base_url + '/jobs', params=params, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()["jobs"]
        
    def get_job_info(self, *job_numbers):
        """Returns information about the specified job(s)

        This call returns a JSON formatted string summarizing basic information about the requested job(s).
        Several jobs are fetched in one request on servers that support it; older servers are asked
        one job at a time.

        Arguments:
            *job_numbers(int): The job(s) about which to return information

        Returns:
            For a single job, a JSON formatted string summarizing the job information,
            {"jobNumber", "properties"}. For several jobs, a list with one entry per job, in the
            order requested: {"jobNumber", "properties"}, or {"jobNumber", "error"} for a job that
            can't be returned (e.g. deleted, or another user's), so one such job doesn't fail the rest.
        """

        self._check_valid_job_list(job_numbers)

        if len(job_numbers) == 1:
            r = requests.get(self._base_url + "/jobs/%d" % job_numbers[0], params=self._auth, headers=self._auth_headers, timeout=self._timeout)
            WebMOREST._check_status(r)
            return r.json()
        return self._get_job_infos(job_numbers)

    def _get_job_infos(self, job_numbers):
        #get_job_info for one or more jobs, always as a list with an "error" entry for an unreadable job
        if getattr(self, '_multi_job_info', True):
            params = self._auth.copy()
            params.update({'jobNumber': ",".join(str(int(job_number)) for job_number in job_numbers)})
            r = requests.get(self._base_url + "/jobs/info", params=params, headers=self._auth_headers, timeout=self._timeout)
            if r.status_code not in (403, 404):
                WebMOREST._check_status(r)
                return r.json()
            #older servers read 'info' as a job number; the route never fails as a whole with 403/404
            self._multi_job_info = False

        info = []
        for job_number in job_numbers:
            r = requests.get(self._base_url + "/jobs/%d" % job_number, params=self._auth, headers=self._auth_headers, timeout=self._timeout)
            if r.status_code in (403, 404):
                try:
                    error = r.json()["error"]
                except (ValueError, KeyError, TypeError):
                    error = "HTTP %d" % r.status_code
                info.append({"jobNumber": int(job_number), "error": error})
            else:
                WebMOREST._check_status(r)
                info.append(r.json())
        return info

    def _check_valid_job_list(self, job_numbers):
        if len(job_numbers) == 0:
            raise ValueError("One or more job number(s) must be specified")

    def get_job_results(self, *job_numbers):
        """Returns detailed results of the calculation (e.g. energy, properties) from the specified job(s).
        
        This call returns a JSON formatted string summarize all of the calculated and parsed properties
        from the specified job. This information is normally summarized on the View Job page.
        
        Arguments:
            *job_numbers(int): The job(s) for which to generate the results
            
        Returns:
            A JSON formatted string summarizing the calculated properties
        """

        self._check_valid_job_list(job_numbers)

        if (len(job_numbers) == 1):
            #handle case of single job, return JSON dictionary for single job
            r = requests.get(self._base_url + "/jobs/%d/results" % job_numbers[0], params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        else:
            #handle case of multiple jobs, return JSON array of dictionaries
            #append other relevant parameters
            params = self._auth.copy()
            params.update({'jobNumber' : ",".join(str(job_number) for job_number in job_numbers)})
            r = requests.get(self._base_url + "/jobs/results", params=params, headers=self._auth_headers, timeout=self._timeout)

        WebMOREST._check_status(r)
        return r.json()
        
    def get_job_geometry(self, job_number):
        """Returns the final optimized geometry from the specified job.
        
        This call returns an XYZ formatted file of the final optimized geometry from the specified job.
        
        Arguments:
            job_number(int): The job about whom to return information
            
        Returns:
            A string containing XYZ formatted optimized geometry
        """
        
        r = requests.get(self._base_url + "/jobs/%d/geometry" % job_number, params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()["xyz"]
        
    def get_job_output(self, job_number):
        """Returns the raw text output from the specified job.
        
        This call returns the textual raw output file from the specified job. For a large output,
        search_job_output and get_job_output_lines return only the lines needed (WebMO 26 or higher).

        Arguments:
            job_number(int): The job about whom to return information
            
        Returns:
            A string containing the contents of the raw output file
        """
        
        r = requests.get(self._base_url + "/jobs/%d/raw_output" % job_number, params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.text

    def search_job_output(self, job_number, search, ignore_case=False, context=None, max_matches=None):
        """Searches the raw output of the specified job for lines containing fixed strings.

        The search runs on the server, so only the matching lines, and the lines around them, are
        transferred. The strings are matched literally (not as regular expressions).

        Arguments:
            job_number(int): The job whose output to search
            search(str or list of str): The string(s) to look for; a line matches if it contains any
                of them (at most 10 strings, each 1 to 200 characters)
            ignore_case(bool): Whether to ignore the case of ASCII letters
            context(int): The number of lines to return before and after each match (0 to 50;
                the server's default is 10)
            max_matches(int): The maximum number of matches to return (1 to 200, the default)

        Returns:
            A dictionary with "jobNumber", "file" (the output file name), "totalLines", "lines" (a
            list of {"line", "text"}, numbered from 1, with "match": True on matching lines and
            "truncated": True on lines cut at 2000 characters), "matches" (the number returned),
            "totalMatches" (the number in the whole file), and "truncated" (True if matches or
            lines were left out, by max_matches or the server's 200 kB response limit)

        Raises:
            UnsupportedServerError: The server can't search job output (WebMO 26 or higher is needed)
        """

        strings = [search] if isinstance(search, str) else list(search)
        params = {"search": strings}
        if ignore_case:
            params["ignoreCase"] = 1
        if context is not None:
            params["context"] = int(context)
        if max_matches is not None:
            params["maxMatches"] = int(max_matches)
        return self._get_output_lines(job_number, params)

    def get_job_output_lines(self, job_number, first=None, last=None, tail=None):
        """Returns some lines of the raw output of the specified job.

        Give either tail, or first (and optionally last). At most 1000 lines are returned.

        Arguments:
            job_number(int): The job whose output to return
            first(int): The first line to return, numbered from 1
            last(int): The last line to return (default: first + 999)
            tail(int): Return the last tail lines instead (1 to 1000)

        Returns:
            A dictionary with "jobNumber", "file", "totalLines", "lines" (a list of {"line",
            "text"}, as in search_job_output) and "truncated" (True if lines were left out by the
            server's 200 kB response limit)

        Raises:
            UnsupportedServerError: The server can't return selected output lines (WebMO 26 or
                higher is needed)
        """

        if (tail is None) == (first is None):
            raise ValueError("Give either tail or first")
        if tail is not None:
            params = {"tail": int(tail)}
        else:
            last = int(first) + 999 if last is None else int(last)
            params = {"lines": "%d-%d" % (int(first), last)}
        return self._get_output_lines(job_number, params)

    def _get_output_lines(self, job_number, params):
        params.update(self._auth)
        r = requests.get(self._base_url + "/jobs/%d/raw_output" % job_number, params=params, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        if not r.headers.get("Content-Type", "").startswith("application/json"):
            #older servers ignore the parameters and return the whole file
            raise UnsupportedServerError("This WebMO server can't search or select lines of job output; "
                                         "WebMO 26 or higher is needed")
        return r.json()

    def get_job_archive(self, *job_numbers):
        """Returns a WebMO archive from the specified job(s).
        
        This call generates and returns a binary WebMO archive (a gzipped tar file, .tgz) of the specified
        job(s), which WebMO can import.
        
        Arguments:
            *job_numbers(int): The job(s) for which to generate the archive
            
        Returns:
            The archive as bytes, to be saved in binary mode (e.g. open(name, "wb"))
        """

        self._check_valid_job_list(job_numbers)

        #append other relevant parameters
        params = self._auth.copy()
        params.update({'jobNumber' : ",".join(str(job_number) for job_number in job_numbers)})
        r = requests.get(self._base_url + "/jobs/archive" % (), params=params, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.content
        
    def get_job_spreadsheet(self, *job_numbers):
        """Returns a spreadsheet summary of the specified job(s).
        
        This call generates and returns a CSV-formatted spreadsheet summary of the specified job(s).
        
        Arguments:
            *job_numbers(int): The job(s) for which to generate the spreadsheet
            
        Returns:
            The raw data (as a string) of the spreadsheet, appropriate for saving to disk
        """

        self._check_valid_job_list(job_numbers)

        #append other relevant parameters
        params = self._auth.copy()
        params.update({'jobNumber' : ",".join(str(job_number) for job_number in job_numbers)})
        r = requests.get(self._base_url + "/jobs/spreadsheet" % (), params=params, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.text
        
    def delete_job(self, job_number):
        """Permanently deletes a WebMO job 
        
        This call deletes the specified job.
        
        Arguments:
            job_number(int): The job to delete
        """
        
        r = requests.delete(self._base_url + "/jobs/%d" % job_number, params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        
    def import_job(self, job_name, output_filename, engine):
        """Imports an existing output file into WebMO
        
        This call imports an existing computational output file, parsing the output and creating a newly
        WebMO job.
        
        Arguments:
            job_name(str): The name of the new WebMO job
            output_filename(str): The filename (full path) of an existing output file to import
            engine(str): The name of the computational engine
            
        Returns:
            The the job number of the new job, upon success
        """
        
        params = self._auth.copy()
        params.update({'jobName' : job_name, 'engine' : engine})
        output_file = {'outputFile' : ('output.log', open(output_filename, 'rb'), 'text/plain')}
        r = requests.post(self._base_url + '/jobs', data=params, files=output_file, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()["jobNumber"]
        
    def submit_job(self, job_name, input_contents, engine, queue=None, nodes=1, ppn=1, structure=None,
                   checkpoint_job=None, **kwargs):
        """Submits and executes a new WebMO job
        
        This call submits and executes a new job to a computational engine, generating a new WebMO job,
        using nodes*ppn total cores.
        
        Arguments:
            job_name(str): The name of the new WebMO job
            input_contents(str): The valid input for submission to the computational engine as its input file
            engine(str): The name of the computational engine
            queue(str, optional): The name of the queue in which to submit the job_name (required for external queues)
            nodes(int, optional): The number of nodes to use; defaults to 1
            ppn(int, optional): The number of cores per node to use; defaults to 1
            structure(str, optional): For a molecular dynamics Prepare and equilibrate job (GROMACS,
                Amber), the PDB file's text (see util.pdb_from_id); WebMO 27 or later. mmCIF is not
                accepted: convert it to PDB first
            checkpoint_job(int, optional): The job this one continues: for a molecular dynamics
                Production or Analyze trajectory job, the job whose system or trajectory it uses; for
                other engines, the job whose checkpoint file it restarts from
            **kwargs(optional): Additional optional fields such as nodeType [PBS],
            resourceList (aka constraints) [SGE/SLURM], timeLimit [SLURM], gpus [SLURM]

        Returns:
            The the job number of the new job, upon success.

        Raises:
            requests.exceptions.HTTPError: The job was refused; for a 422 (e.g. a Production job whose
                starting job has no saved system), the server's reason is in the message.
        """

        params = self._auth.copy()
        params.update({'jobName' : job_name, 'engine' : engine, 'inputFile': input_contents,
            'queue': queue, 'nodes': nodes, 'ppn': ppn, **kwargs})
        if structure is not None:
            params['structure'] = structure
        if checkpoint_job is not None:
            params['checkpointFile'] = str(int(checkpoint_job))
        r = requests.post(self._base_url + '/jobs', data=params, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()["jobNumber"]
        
    #
    # Template resource
    #
    def get_templates(self, engine):
        """Fetches a list of job templates available to the current user

        This call returns a dictionary of available templates and associated job variables.

        Arguments:
            engine(str): The name of the computational engine for which to fetch templates.

        Returns:
            A dictionary of available templates, {name: template}; each template includes its 'name'
        """

        r = requests.get(self._base_url + "/templates/%s" % engine, params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        templates = r.json()["templates"]
        for name, template in templates.items():
            template.setdefault("name", name)  #older servers do not include it
        return templates


    def generate_input(self, template, variables, auto_defaults=True):
        """Generates an input file from the specified template and dictionary of template job variables.

        This call returns a text-formatted input file appropriate for submission.

        Arguments:
            template(dict): The desired job tempate (from get_templates)
            variables(dict): A dictionary of variables to be used to generate the input file from the template.
            auto_defaults(bool): Automatically use WebMO default values for omitted template variables

        Returns:
            A text-formatted input file
        """
        amend_variables = variables.copy()
        #handle booleans, converting False to '' if the template variable is a checkbox
        for var in amend_variables:
            if isinstance(amend_variables[var], bool) and (var in template['variables']) and (template['variables'][var]['type'] == 'checkbox'):
                if amend_variables[var] == False:
                    amend_variables[var] = ''
        #add in defaults, if appropriate
        if auto_defaults:
            #update and amend 'variables' with default values for missing template parameters
            for var in template['variables']:
                if not var in variables:
                    amend_variables[var] = template['variables'][var]['default']

        #append other relevant paramters
        params = self._auth.copy()
        params.update({'variables' : json.dumps(amend_variables)})
        r = requests.get(self._base_url + "/templates/%s" % template['id'], params=params, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.text

    def estimate_job(self, template, variables, queue=None, nodes=None, ppn=None, scan_points=None,
                     scan_optimized=False):
        """Estimates the CPU time of a planned job, and recommends density fitting and direct SCF, as WebMO does

        This call gives the estimate shown on WebMO's job submission page, from the server's current
        timing data. Requires WebMO 26 or higher. The timing data is fetched on the first call and
        reused by later ones.

        Arguments:
            template(dict): The desired job template (from get_templates)
            variables(dict): The job variables, as for generate_input
            queue(str, optional): The server or queue the job will run on, as for submit_job; defaults to the first
            nodes(int, optional): The number of nodes, as for submit_job; defaults to the 'nodes' variable, or 1
            ppn(int, optional): The number of cores per node, as for submit_job; defaults to the 'ppn' or
                'nproc' variable, or 1
            scan_points(int, optional): For a Coordinate Scan, the number of scan points
            scan_optimized(bool, optional): For a Coordinate Scan, whether each point is optimized

        Returns:
            A dictionary: 'seconds' (-1 when WebMO can't estimate the job, with 'unknown_reason' saying why),
            'formatted' (e.g. "~20-40 minutes", or "unknown"), 'recommend' ({'densityFitting': 'on' or '',
            'directSCF': 'on' or ''}, only for settings not already in variables), 'notes', and the details
            used: 'stoichiometry', 'natoms', 'nbasis', 'method', 'basis', 'unrestricted', 'density_fitting',
            'cores', 'scale'

        Raises:
            UnsupportedServerError: The server is older than WebMO 26
        """
        from . import estimate

        if getattr(self, '_estimate_data', None) is None:
            self._estimate_data = estimate.fetch_data(self)
        return estimate.estimate(self._estimate_data, self.get_engines(), template, variables,
            cores=estimate.job_cores(variables, nodes, ppn), queue=queue, scan_points=scan_points,
            scan_optimized=scan_optimized)

    #
    # Engines resource
    #
    def get_engines(self, target_user=""):
        """Fetches a list of computational engines available to the current user or specified target user

        This call returns a JSON-formatted list of available engines and associated queues.

        Arguments:
            target_user(str, optional): The target username whose folders are retrieved. Otherwise, uses the authenticated user.

        Returns:
            A JSON-formatted list of available engines, associated queues/servers, and
            node and processor limits.
        """

        #append other relevant parameters
        params = self._auth.copy()
        params.update({'user' : target_user})
        r = requests.get(self._base_url + "/engines", params=params, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()["engines"]

    #
    # Jupyter-related
    #
    async def display_job_property(self, job_number, property_name, property_index=1, peak_width=0.0, tms_shift=0.0, proton_coupling=0.0, nmr_field=400.0, x_range=None, y_range=None, width=400, height=400, background_color=(255,255,255), transparent_background=False, rotate=(0.,0.,0.)):
        """Uses Javascript and IPython to display an image of the specified molecule and property,
        calculated from a previous WebMO job.
        
        This call outputs (via IPython) a PNG-formatted image of the molecule and property into the
        Jupyter notebook cell. Requires IPython and WebMO 24 or higher. This is an asynchronous
        method that must be 'await'ed, e.g. image = await rest.display_job_property(...)
        
        Arguments:
            job_number(int): The job about whom to return information
            property_name(str): The name of the property to display. Must be one of 'geometry', 'dipole_moment', 'partial_charges', 'vibrational_mode', 'mo' (molecular orbital), 'esp' (electrostatic potential), 'nucleophilic', 'electrophilic', 'radical', 'nbo' (natural bonding orbital), 'nho' (natural hybrid orbital), 'nao' (natural atomic orbital), or various spectra ('ir_spectrum', 'raman_spectrum', 'vcd_spectrum', 'uvvis_spectrum', 'hnmr_spectrum', 'cnmr_spectrum')
            property_index(int, optional): The 1-based index of the property to display, e.g. which vibrational or orbital

            x_range(float,float,optional): A tuple specifying the min/max x-range for spectra; can be reversed to invert axis
            y_range(float,float,optional): A tuple specifying the min/max y-range for spectra; can be reversed to invert axis
            peak_width(float, optional): The peak width to use for spectra; default is spectrum-type specific
            tms_shift(float, optional): The chemical shift of TMS (in ppm, at same level of theory), which can be used for H1 NMR spectra
            proton_coupling(float, optional): The proton-proton coupling (in Hz), which can be used for H1 NMR spectra
            nmr_field(float, optional): The NMR field strength (in MHz), which can be used for H1 NMR spectra

            width(int, optional): The approximate width (in pixels) of the image to display (defaults to 400px)
            height(int, optional): The approximate height (in pixels) of the image to display (defaults to 300px)
            background_color(int,int,int,optional): A tuple specifying the (r,g,b) color of the background, where each color intensity is [0,255]
            transparent_background(boolean,optional): Whether the background is transparent or opaque
            rotate(int,int,int,optional): A tuple specifying the desired rotation (in degrees) of the molecule about the x,y,z axes about the "default" orientation
            
        Returns:
            An EmbeddedImage object, which can be displayed and further manipulated.
        """
        self._check_ipython()

        if self._init_javascript:
            print("Loading required Javascript...")
            self._inject_javascript()

        if self._callback_listener is None:
            await self._create_callback_listener()

        javascript_string = self._property_javascript(job_number, property_name, property_index, peak_width, tms_shift,
            proton_coupling, nmr_field, x_range, y_range, width, height, background_color, transparent_background,
            rotate, self._callback_port)

        #display the Javascript for execution
        display(Javascript(javascript_string))
        clear_output()
        #wait for the Javascript callback and process / display the result
        return await self._process_callback_response()

    def render_job_property(self, job_number, property_name, filename=None, property_index=1, peak_width=0.0, tms_shift=0.0, proton_coupling=0.0, nmr_field=400.0, x_range=None, y_range=None, width=400, height=400, background_color=(255,255,255), transparent_background=False, rotate=(0.,0.,0.), timeout=60):
        """Renders an image of the specified molecule and property in a headless browser, outside Jupyter.

        This produces the same PNG-formatted image as display_job_property, but from any Python script,
        using WebMO's viewers in headless Chromium. The browser is started on first use and reused for
        later calls; call close_renderer() to shut it down early. Requires WebMO 24 or higher and the
        optional Playwright dependency: pip install 'webmo[render]' && python -m playwright install chromium

        This is a regular (synchronous) method and cannot be called inside a running asyncio event loop,
        such as a Jupyter notebook; use 'await display_job_property(...)' there instead.

        Arguments:
            job_number(int): The job about whom to return information
            property_name(str): The name of the property to display; see display_job_property for the choices
            filename(str, optional): If given, the image is also saved to this path. A "png" extension is added, if not provided.
            timeout(float, optional): Seconds to wait for the image (default 60)

            All other arguments are as for display_job_property.

        Returns:
            The PNG-formatted image, as bytes.
        """
        from .render import HeadlessRenderer

        #checked only before the browser starts: Playwright's sync API then runs its own event loop
        if getattr(self, '_renderer', None) is None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                raise RuntimeError("render_job_property cannot run inside an asyncio event loop (e.g. Jupyter); "
                                   "use 'await display_job_property(...)' there instead")

        javascript_string = self._property_javascript(job_number, property_name, property_index, peak_width, tms_shift,
            proton_coupling, nmr_field, x_range, y_range, width, height, background_color, transparent_background,
            rotate)

        if getattr(self, '_renderer', None) is None:
            config = self.get_status_info()
            if int(config["version"].split(".")[0]) < 24:
                raise RuntimeError("Rendering images requires WebMO 24 or higher")
            self._renderer = HeadlessRenderer(self._viewer_setup_html(config), timeout)
        data = self._renderer.render(javascript_string, timeout)

        if filename:
            if not filename.endswith(".png"):
                filename += ".png"
            with open(filename, 'wb') as fp:
                fp.write(data)
        return data

    def close_renderer(self):
        """Shuts down the headless browser started by render_job_property, if any."""
        if getattr(self, '_renderer', None) is not None:
            self._renderer.close()
            self._renderer = None

    def _property_javascript(self, job_number, property_name, property_index=1, peak_width=0.0, tms_shift=0.0,
            proton_coupling=0.0, nmr_field=400.0, x_range=None, y_range=None, width=400, height=400,
            background_color=(255,255,255), transparent_background=False, rotate=(0.,0.,0.), callback_port=0):
        """Builds the Javascript that draws the specified property and requests a screenshot of it.

        Shared by display_job_property (Jupyter) and render_job_property (headless browser); see
        display_job_property for the arguments. callback_port is where the screenshot is sent in Jupyter.

        Returns:
            The Javascript to evaluate in a page prepared with _viewer_setup_html
        """
        from math import sqrt

        r = requests.get(self._base_url + "/jobs/%d/geometry" % job_number, params=self._auth, headers=self._auth_headers, timeout=self._timeout)
        WebMOREST._check_status(r)
        geometryJSON = json.dumps(r.json())
        geometryJSON = geometryJSON.replace("\\", "\\\\")
        
        results = self.get_job_results(job_number)
        
        javascript_string = self._set_moledit_size(width,height)
        javascript_string += self._set_moledit_background(background_color[0],background_color[1],background_color[2])
        javascript_string += self._set_moledit_geometry(geometryJSON)
        
        if property_index <= 0:
            raise ValueError("Invalid property_index specified")
        
        property_string = ""
        WAVEFUNCTION_PROPERTIES = ["mo", "nao", "nho", "nbo", "esp", "nucleophilic", "electrophilic", "radical"]
        SURFACE_PROPERTIES = ["esp", "nucleophilic", "electrophilic", "radical"]
        try:
            if property_name == "geometry":
                #do nothing special
                pass

            elif property_name == "dipole_moment":
                dipole_moment = results['properties']['dipole_moment']
                total_dipole = sqrt(dipole_moment[0]**2 + dipole_moment[1]**2 + dipole_moment[2]**2)
                property_string = "%f:%f:%f:%f" % (*dipole_moment,total_dipole)
                javascript_string += self._set_moledit_dipole_moment(property_string)
            
            elif property_name == "partial_charges":
                partial_charges = results['properties']['partial_charges']['mulliken']
                for i in range(len(partial_charges)):
                    property_string += "%d,X,%f:" % (i+1,partial_charges[i])
                property_string = property_string.rstrip(":")
                javascript_string += self._set_moledit_partial_charge(property_string)
            
            elif property_name == "vibrational_mode":
                frequency = results['properties']['vibrations']['frequencies'][property_index-1]
                displacements = results['properties']['vibrations']['displacement'][property_index-1]
                for i in range(len(displacements)//3):
                    property_string += "%d,%f,%f,%f:" % (i+1,displacements[i*3+0],displacements[i*3+1],displacements[i*3+2])
                property_string = property_string.rstrip(":")
                javascript_string += self._set_moledit_vibrational_mode(property_string, property_index, frequency, 1.0)
            
            elif property_name in WAVEFUNCTION_PROPERTIES:
                if property_name in SURFACE_PROPERTIES:
                    property_index = 0 #this is required
                javascript_string += self._rotate_moledit_view(rotate[0],rotate[1],rotate[2])
                javascript_string += self._set_moledit_wavefunction(job_number, property_name, property_index, transparent_background, callback_port) #handles screenshot in callback
            
            elif property_name in ["ir_spectrum", "raman_spectrum", "vcd_spectrum"]:
                frequencies = results['properties']['vibrations']['frequencies']
                if property_name == "ir_spectrum":
                    intensities = results['properties']['vibrations']['intensities']['IR']
                elif property_name == "raman_spectrum":
                    intensities = results['properties']['vibrations']['intensities']['raman']
                else:
                    intensities = results['properties']['vibrations']['intensities']['VCD']

                for i in range(len(frequencies)):
                    property_string += "%d,-,%f,%f:" % (i+1,frequencies[i],intensities[i])
                property_string = property_string.rstrip(":")

                if property_name == "ir_spectrum":
                    javascript_string += self._set_datagrapher_ir_spectrum(property_string, peak_width if peak_width > 0 else 40.0)
                elif property_name == "raman_spectrum":
                    javascript_string += self._set_datagrapher_raman_spectrum(property_string, peak_width if peak_width > 0 else 40.0)
                else:
                    javascript_string += self._set_datagrapher_vcd_spectrum(property_string, peak_width if peak_width > 0 else 40.0)

            elif property_name == "uvvis_spectrum":
                transition_energies = results['properties']['excited_states']['transition_energies']
                intensities = results['properties']['excited_states']['intensities']
                units = results['properties']['excited_states']['units']

                for i in range(len(transition_energies)):
                    property_string += "%d,-,%f,%f:" % (i+1,transition_energies[i],intensities[i])
                property_string = property_string.rstrip(":")

                javascript_string += self._set_datagrapher_uvvis_spectrum(property_string, units, peak_width if peak_width > 0 else 20.0)

            elif property_name == "hnmr_spectrum" or property_name == "cnmr_spectrum":
                symbols = results['symbols']
                isotropic = results['properties']['nmr_shifts']['isotropic']
                anisotropy = results['properties']['nmr_shifts']['anisotropy']

                for i in range(len(isotropic)):
                    if tms_shift > 0 and symbols[i] == "H":
                        isotropic[i] = tms_shift - isotropic[i] #apply the TMS shift, if provided
                    property_string += "%d,%s,%f,%f:" % (i+1,symbols[i],isotropic[i],anisotropy[i])
                property_string = property_string.rstrip(":")

                atom_type = "C" if property_name == "cnmr_spectrum" else "H"
                peak_width  = peak_width if peak_width > 0 else 0.001
                relative_spectrum = 1 if tms_shift > 0 and atom_type == "H" else 0

                if atom_type == "H" and proton_coupling > 0:
                    javascript_string += self._set_datagrapher_h1nmr_spectrum(property_string, peak_width, proton_coupling, nmr_field, relative_spectrum)
                else:
                    javascript_string += self._set_datagrapher_nmr_spectrum(property_string, atom_type, peak_width, relative_spectrum)

            else:
                raise ValueError("Invalid property_name specified")
        except (KeyError, IndexError, TypeError):
            raise ValueError("Job %d has no %s data for '%s'%s" % (job_number,
                _PROPERTY_DATA.get(property_name, property_name), property_name,
                " (or property_index %d is out of range)" % property_index if property_index > 1 else "")) from None

        if not property_name in WAVEFUNCTION_PROPERTIES: #these are already done in the setWavefunction callback
            if property_name.endswith("spectrum"):
                if x_range is not None:
                    javascript_string += self._set_x_range(x_range[0], x_range[1])
                if y_range is not None:
                    javascript_string += self._set_y_range(y_range[0], y_range[1])
                javascript_string += self._display_datagrapher_screenshot(callback_port)
            else:
                javascript_string += self._rotate_moledit_view(rotate[0],rotate[1],rotate[2])
                javascript_string += self._display_moledit_screenshot(transparent_background, callback_port)

        return "_call_when_ready(function(){%s})" % javascript_string


    #
    # Status resource
    #
    def get_status_info(self):
        """Returns information about the specified WebMO instance
        
        This call returns a JSON formatted string summarizing basic status information about the specified WebMO instance.
        
        Arguments:
            None
            
        Returns:
            A JSON formatted string summarizing the status information
        """
        
        r = requests.get(self._base_url + "/status", timeout=self._timeout)
        WebMOREST._check_status(r)
        return r.json()
        
        
    #
    # Helper functions
    #
    def wait_for_job(self, *job_numbers, poll_frequency=None, timeout=None, callback=None):
        """Waits for completion of the specified WebMO jobs(s)

        This call blocks until the specified WebMO job(s) have all finished executing (successfully or
        not), or until the timeout. By default it polls often at first and then less often: every 5 s
        for the first minute, then every 30 s, 1 minute and 2 minutes, and every 5 minutes after the
        first 76 minutes. Network errors and server errors (5xx) are retried, waiting longer after
        each one (up to 10 minutes).

        Arguments:
            job_numbers(int): The job(s) to wait for
            poll_frequency(float, optional): A fixed interval between status checks, in seconds,
                instead of the default schedule
            timeout(float, optional): The longest time to wait, in seconds; the default None waits
                until every job has finished
            callback(function, optional): Called as callback(job_number, info) whenever a job's status
                changes, with that job's get_job_info entry ({"jobNumber", "properties"}, or
                {"jobNumber", "error"} for a job that was deleted or can't be read)

        Returns:
            A dictionary from each job number to its status: 'complete' or 'failed' for a job that
            finished; its current status (e.g. 'running') if the timeout came first ('' if it couldn't
            be read at all); or None for a job that was deleted or can't be read

        Raises:
            SessionExpiredError: The REST session expired or was revoked during the wait
        """
        self._check_valid_job_list(job_numbers)
        status = {int(job_number): '' for job_number in job_numbers}
        started = time.monotonic()
        failures = 0

        while True:
            pending = [n for n, s in status.items() if s is not None and s not in _FINISHED]
            try:
                infos = self._get_job_infos(pending)
                failures = 0
            except SessionExpiredError:
                raise
            except requests.exceptions.HTTPError as e:
                if e.response is None or e.response.status_code < 500:
                    raise
                infos, failures = [], failures + 1
            except requests.exceptions.RequestException:
                infos, failures = [], failures + 1

            for info in infos:
                job_number = int(info['jobNumber'])
                new = None if 'error' in info else info['properties'].get('jobStatus', '')
                if new != status.get(job_number, new):
                    status[job_number] = new
                    if callback is not None:
                        callback(job_number, info)

            elapsed = time.monotonic() - started
            if all(s is None or s in _FINISHED for s in status.values()):
                return status
            if timeout is not None and elapsed >= timeout:
                return status

            interval = poll_frequency if poll_frequency else WebMOREST._wait_interval(elapsed)
            if failures:
                interval = min(interval * 2 ** min(failures, 5), _WAIT_MAX_RETRY_INTERVAL)
            if timeout is not None:
                interval = min(interval, timeout - elapsed)
            time.sleep(interval)

    @staticmethod
    def _wait_interval(elapsed):
        for until, interval in _WAIT_SCHEDULE:
            if elapsed < until:
                return interval
        return _WAIT_LATE_INTERVAL

    #
    # Private helper methods
    #
    @staticmethod
    def _check_status(response, login=False):
        #a 401 means the session token is invalid, expired or revoked, except when logging in
        if getattr(response, 'status_code', None) == 401 and not login:
            raise SessionExpiredError("401 Unauthorized: the REST session has expired or was revoked; log in again"
                                      "\nResponse Body: %s" % response.text[:500], response=response)
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            # Grab the original message and append the body
            new_message = f"{e.args[0]}\nResponse Body: {response.text[:500]}"
            # Overwrite the exception arguments with your new message
            e.args = (new_message,)
            raise e

    @staticmethod
    def _is_mfa_required(response):
        #MFA-enabled users without a valid code receive a 401 flagged with mfaRequired;
        #an MFA lockout is flagged the same way, but prompting for a code would not help
        if response.status_code != 401:
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        return body.get('mfaRequired', False) and body.get('error') == 'MFA code required'

    def _viewer_setup_html(self, config):
        """Returns the HTML that loads WebMO's MolEdit and DataGrapher viewers into a page.

        Used for the Jupyter notebook (_inject_javascript) and the headless renderer (render_job_property).

        Arguments:
            config(dict): The server status information, from get_status_info()
        """
        return "\
                <script src='%s/javascript/jquery.js'></script>\
                <script src='%s/javascript/moledit_js/moledit_js.nocache.js'></script>\
                <script src='%s/javascript/jupyter_moledit.js'></script>\
                <script>\
                    if(document.getElementById('moledit-panel'))\
                        document.getElementById('moledit-panel').remove();\
                    if(document.getElementById('datagrapher-panel'))\
                        document.getElementById('datagrapher-panel').remove();\
                    moledit_div = document.createElement('div');\
                    moledit_div.innerHTML = \"<DIV ID='moledit-panel' CLASS='gwt-app' STYLE='width:300px; height:300px; visibility: hidden; position: absolute' orbitalSrc='%s/get_orbital.cgi' viewOnly='true' isJupyter='true'></DIV><DIV ID='datagrapher-panel' CLASS='gwt-app' STYLE='width: 300px; height: 300px; visibility: hidden; position: absolute'></DIV>\";\
                    document.body.prepend(moledit_div);\
                    var exception_count = 0;\
                    function _call_when_ready(func) {\
                        const ready = document.getElementById('moledit-panel').children.length > 0 && document.getElementById('datagrapher-panel').children.length > 0 && _render_lock();\
                        if (!ready) {\
                            setTimeout(function() {_call_when_ready(func)}, 100);\
                            return;\
                        }\
                        try {\
                            func();\
                            exception_count=0;\
                        }\
                        catch(e) {\
                            console.log(e);\
                            _clear_lock();\
                            if (exception_count++ < 3)\
                                setTimeout(function() {_call_when_ready(func)}, 1000);\
                        }\
                    }\
                    function _render_lock() {\
                        if (window.render_lock > 0 && Date.now() - window.render_lock < 5000) {\
                            return false;\
                        }\
                        else {\
                            window.render_lock = Date.now();\
                            return true;\
                        }\
                    }\
                    function _clear_lock() {\
                        window.render_lock = 0;\
                    }\
                </script>" % (config['url_html'], config['url_html'], config['url_html'], config['url_cgi'])

    def _inject_javascript(self):
        if self._init_javascript:
            config = self.get_status_info()
            major_version = int(config["version"].split(".")[0])
            
            #ensure WebMO support as well, otherwise disable IPython features
            if major_version < 24:
                global has_ipython
                has_ipython = False
                return
                
            try:
                ipython = get_ipython()
                ipython.run_cell_magic("html", "", self._viewer_setup_html(config))
                self._init_javascript = False
            except:
                has_ipython = False

    def _check_ipython(self):
        if not has_ipython:
            raise NotImplementedError("IPython and WebMO 24+ are required for this feature")
        
    def _set_moledit_geometry(self,geometryJSON):
        return "_set_moledit_geometry('%s');" % geometryJSON
        
    def _set_moledit_dipole_moment(self, value):
        return "_set_moledit_dipole_moment('%s');" % value
        
    def _set_moledit_partial_charge(self, value):
        return "_set_moledit_partial_charge('%s');" % value
        
    def _set_moledit_vibrational_mode(self, value, mode, freq, scale):
        return "_set_moledit_vibrational_mode('%s', %d, %f, %f);" % (value, mode, freq, scale)
    
    def _set_moledit_wavefunction(self, job_number, wavefunction_type, mo_index, transparent_background, callback_port):
        return "_set_moledit_wavefunction(%d,'%s', %d, %d, %s);" % (job_number, wavefunction_type, mo_index, callback_port, 'true' if transparent_background else 'false')
        
    def _set_datagrapher_ir_spectrum(self, value, peak_width):
        return "_set_datagrapher_ir_spectrum('%s', %f);" % (value, peak_width)

    def _set_datagrapher_raman_spectrum(self, value, peak_width):
        return "_set_datagrapher_raman_spectrum('%s', %f);" % (value, peak_width)

    def _set_datagrapher_vcd_spectrum(self, value, peak_width):
        return "_set_datagrapher_vcd_spectrum('%s', %f);" % (value, peak_width)

    def _set_datagrapher_uvvis_spectrum(self, value, units, peak_width):
        return "_set_datagrapher_uvvis_spectrum('%s', '%s', %f);" % (value, units, peak_width)

    def _set_datagrapher_nmr_spectrum(self, value, atom_type, peak_width, relative_spectrum):
        return "_set_datagrapher_nmr_spectrum('%s', '%s', %f, %d);" % (value, atom_type, peak_width, relative_spectrum)

    def _set_datagrapher_h1nmr_spectrum(self, value, peak_width, proton_coupling, nmr_field, relative_spectrum):
        return "_set_datagrapher_h1nmr_spectrum('%s', %f, %f, %f, %d);" % (value, peak_width, proton_coupling, nmr_field, relative_spectrum)

    def _set_x_range(self, min, max):
        return "_set_x_range(%f, %f);" % (min, max)

    def _set_y_range(self, min, max):
        return "_set_y_range(%f, %f);" % (min, max)

    def _set_moledit_size(self,width,height):
        return "_set_moledit_size(%d,%d);" % (width, height)
        
    def _set_moledit_background(self,r,g,b):
        return "_set_moledit_background(%d,%d,%d);" % (r, g, b)
        
    def _rotate_moledit_view(self,rx,ry,rz):
         return "_rotate_moledit_view(%f,%f,%f);" % (rx, ry, rz)
            
    def _display_moledit_screenshot(self, transparent_background, callback_port):
        return "_display_moledit_screenshot(%d,%s);" % (callback_port, 'true' if transparent_background else 'false')

    def _display_datagrapher_screenshot(self, callback_port):
        return "_display_datagrapher_screenshot(%d);" % callback_port

    #
    # Methods for handling WebSocket data connections and callbacks
    #
    async def _create_callback_listener(self):
        from weakref import ref
        from random import randint
        from websockets.server import serve

        #create a weak reference to self, otherwise the cyclic reference
        #between the server and WebMOREST will prevent destruction due to
        #custom __dell__ method
        self_weakref = ref(self)
        async def _websocket_callback(websocket):
            async for message in websocket:
                self_weakref()._websocket_response_queue.append(message)

        #generate a random port between 50-60k, in the unreserved range
        self._callback_port = 50000 + randint(1,10000)
        self._callback_listener = await serve(_websocket_callback, port=self._callback_port)

        self._websocket_response_queue = []

    async def _process_callback_response(self):
        from base64 import b64decode
        TIMEOUT = 60

        json_msg = None
        for i in range(TIMEOUT):
            await asyncio.sleep(1)

            if len(self._websocket_response_queue) > 0:
                json_msg = self._websocket_response_queue.pop(0)
                break

        #Handle timeout waiting for response
        if json_msg is None:
            print("Timeout waiting for response from Javascript")
            return

        result = json.loads(json_msg)

        #create and return the image
        base64_image_data = result['imageURI'].split(",",2)[1]
        decoded_image_data = b64decode(base64_image_data);

        return EmbeddedImage(data=decoded_image_data)

if has_ipython:
    class EmbeddedImage(Image):
        """The EmbeddedImage class is a IPython-displayable image object with additional functionality.

    The EmbeddedImage class is a Jupyter-renderable image object, derived from IPython.display.image.   
        However, the EmbeddedImage also adds additional utility conversion methods.
        """
        def __init__(self, data):
            super().__init__(data)

        def save(self, filename):
            """Saves the EmbeddedImage to disk as a PNG-formatted image.

            This call saves the EmbeddedImage object to disk as PNG-formatted image.

            Arguments:
                filename(str): The path to the target PNG file. A "png" extension is added, if not provided.

            Returns:
                None
            """
            if not filename.endswith(".png"):
                filename += ".png"
            with open(filename, 'wb') as fp:
                fp.write(self.data)

        def to_pil_image(self):
            """Returns an equivalent Pillow (PIL) Image object.

            This call converts and returns and equivalent Pillow (PIL) Image representation of the
            current EmbeddedImage object, for further manipulation.

            Arguments:
                None

            Returns:
                A Pillow PIL.Image.Image object.
            """
            from PIL import Image
            from io import BytesIO

            return Image.open(BytesIO(self.data))

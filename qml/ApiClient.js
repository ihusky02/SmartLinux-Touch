.pragma library

var baseUrl = "http://127.0.0.1:48722";

function request(method, path, payload, callback) {
    var xhr = new XMLHttpRequest();
    xhr.open(method, baseUrl + path);
    xhr.setRequestHeader("Content-Type", "application/json; charset=utf-8");
    xhr.onreadystatechange = function() {
        if (xhr.readyState === XMLHttpRequest.DONE) {
            var parsed = null;
            try {
                if (xhr.responseText) {
                    parsed = JSON.parse(xhr.responseText);
                }
            } catch (e) {
                parsed = { error: xhr.responseText };
            }
            if (xhr.status >= 200 && xhr.status < 300) {
                callback(null, parsed || {});
            } else {
                var msg = (parsed && parsed.error) ? parsed.error : ("HTTP " + xhr.status);
                callback(msg, parsed);
            }
        }
    };
    xhr.onerror = function() {
        callback("Brak połączenia z lokalnym demonem mostka (" + baseUrl + ")", null);
    };
    if (payload !== null && payload !== undefined) {
        xhr.send(JSON.stringify(payload));
    } else {
        xhr.send();
    }
}

function getState(cb) {
    request("GET", "/api/v1/local/state", null, cb);
}

function postJson(path, payload, cb) {
    request("POST", path, payload || {}, cb);
}

function deleteReq(path, cb) {
    request("DELETE", path, null, cb);
}

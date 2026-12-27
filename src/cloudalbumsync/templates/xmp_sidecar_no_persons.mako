## XMP sidecar without person names and face regions, for `spool.xmp_person_names: false`.
##
## Based on osxphotos/templates/xmp_sidecar.mako from osxphotos 0.78.3
## (https://github.com/RhetTbull/osxphotos). Changes: PersonInImage, mwg-rs:Regions and
## MP:RegionInfo are removed, and the extension comes from `photo_path`, because osxphotos sets
## `extension` from the original file name for custom templates. That is wrong for edited copies.
##
## MIT License
##
## Copyright (c) 2019-2026 Rhet Turnbull
##
## Permission is hereby granted, free of charge, to any person obtaining a copy
## of this software and associated documentation files (the "Software"), to deal
## in the Software without restriction, including without limitation the rights
## to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
## copies of the Software, and to permit persons to whom the Software is
## furnished to do so, subject to the following conditions:
##
## The above copyright notice and this permission notice shall be included in all
## copies or substantial portions of the Software.
##
## THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
## IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
## FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
## AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
## LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
## OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
## SOFTWARE.
<%def name="photoshop_sidecar_for_extension(extension)">
        <photoshop:SidecarForExtension>${extension}</photoshop:SidecarForExtension>
</%def>

<%def name="dc_description(desc)">
    % if desc is None:
        <dc:description>
         <rdf:Alt>
          <rdf:li xml:lang='x-default'/>
         </rdf:Alt>
        </dc:description>
    % else:
        <dc:description>
        <rdf:Alt>
         <rdf:li xml:lang='x-default'>${desc | x}</rdf:li>
        </rdf:Alt>
        </dc:description>
    % endif
</%def>

<%def name="dc_title(title)">
    % if title is None:
        <dc:title>
         <rdf:Alt>
          <rdf:li xml:lang='x-default'/>
         </rdf:Alt>
        </dc:title>
    % else:
        <dc:title>
         <rdf:Alt>
          <rdf:li xml:lang='x-default'>${title | x}</rdf:li>
         </rdf:Alt>
        </dc:title>
    % endif
</%def>

<%def name="dc_subject(subject)">
    % if subject:
        <dc:subject>
         <rdf:Bag>
         % for subj in subject:
          <rdf:li>${subj | x}</rdf:li>
         % endfor
         </rdf:Bag>
        </dc:subject>
    % endif
</%def>

<%def name="dc_datecreated(date)">
    % if date is not None:
        <photoshop:DateCreated>${date.isoformat()}</photoshop:DateCreated>
    % endif
</%def>

<%def name="dk_tagslist(keywords)">
    % if keywords:
        <digiKam:TagsList>
        <rdf:Seq>
         % for keyword in keywords:
          <rdf:li>${keyword | x}</rdf:li>
         % endfor
        </rdf:Seq>
        </digiKam:TagsList>
    % endif
</%def>

<%def name="adobe_createdate(date)">
    % if date is not None:
        <xmp:CreateDate>${date.strftime("%Y-%m-%dT%H:%M:%S")}</xmp:CreateDate>
    % endif
</%def>

<%def name="adobe_modifydate(date)">
    % if date is not None:
        <xmp:ModifyDate>${date.strftime("%Y-%m-%dT%H:%M:%S")}</xmp:ModifyDate>
    % endif
</%def>

<%def name="xmp_rating(rating)">
    % if rating is not None:
        <xmp:Rating>${rating}</xmp:Rating>
    % endif
</%def>

<%def name="gps_info(latitude, longitude)">
    % if latitude is not None and longitude is not None:
        <exif:GPSLongitude>${int(abs(longitude))},${(abs(longitude) % 1) * 60}${"E" if longitude >= 0 else "W"}</exif:GPSLongitude>
        <exif:GPSLatitude>${int(abs(latitude))},${(abs(latitude) % 1) * 60}${"N" if latitude >= 0 else "S"}</exif:GPSLatitude>
    % endif
</%def>

<?xpacket begin="${"\uFEFF"}" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="osxphotos">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about=""
 xmlns:dc="http://purl.org/dc/elements/1.1/"
 xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">
 ${photoshop_sidecar_for_extension(photo_path.suffix[1:])}
 ${dc_description(description)}
 ${dc_title(photo.title)}
 ${dc_subject(subjects)}
 ${dc_datecreated(photo.date)}
</rdf:Description>

<rdf:Description rdf:about=""
 xmlns:digiKam='http://www.digikam.org/ns/1.0/'>
 ${dk_tagslist(keywords)}
</rdf:Description>

<rdf:Description rdf:about=""
 xmlns:xmp='http://ns.adobe.com/xap/1.0/'>
 ${adobe_createdate(photo.date)}
 ${adobe_modifydate(photo.date)}
 ${xmp_rating(rating)}
</rdf:Description>

<rdf:Description rdf:about=""
 xmlns:exif='http://ns.adobe.com/exif/1.0/'>
 ${gps_info(*location)}
</rdf:Description>

</rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>

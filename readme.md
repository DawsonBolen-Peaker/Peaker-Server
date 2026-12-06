# Peaker Doc Server

## This is the Peaker Doc Server Responsible for processing files, and api requests from the app

## Overview

# OCR
- The server Automatically processes documents with Aure Document Intelligence which will add an invisible OCR Text Layer over the documents

- The program outputs a confidence score for each word, it can be wrong, and based off confidence score, it is easy to predict which ones are wrong

- The program Records pages with low confidence scores in the database

- Document Intelligence will also rotate pages if needed

# Claude
- The documents are processed by Claude. Which will analyze certain pages as images and correct their OCR if Necassary

- Most importantly, Claude will determine similar sections based on content to be added to the chunks table and add metadata to create a more intelligent search

- Other types of files can be chunked too, if they are more visual than text based, claude will add it to the chunks as more of a description for searching it

- It is however, difficult for Claude to then output where text should go, so Ideally it won't do OCR, Doc Intel is likely just as good anyways, but claude has more reasoning behind it to handle diagrams and charts where OCR itself doesn't matter as much as a searchable description

- Claude will rename and move root folders with generic names, I have told it to be less aggressive in doing so compared to earlier iterations

- I have instructed it to only do this for the Locomotive_scans folder, that is where unnamed scans come in. The other folders should A: Take presedence, they were there first before we rescanned anything so all duplicates will be marked in Locomotive_scans



# SharePoint

- SharePoint has become less and less important across each iteration of my app, but it is useful for several things

- Auth: It works as the authentication for the app. Everyone needs access to the SharePoint site and must be logged into microsoft in order to do so. This also protects the server as well as you need an authenticated token in order to make requests

- All files on root folders that are tracked are also uploaded to SharePoint, I do not have the syncing perfect though, I could at somepoint but I have nothing yet that will move a file that was moved in the file system to a different folder in SharePoint

- Thumbnails: Document thumbnails come from SharePoint

# API
The API works with several services and the server to communicate to the Peaker Document Library React Application

The claude API chat uses full text search and has claude come up with queries, read data, then answer questions and return references

